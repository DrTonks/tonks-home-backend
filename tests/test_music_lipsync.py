"""Music lip-sync API, incremental processing, and optional real codec coverage."""
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from importlib.util import find_spec
import io
import os
from pathlib import Path
import sqlite3
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from sleepy_app.app import create_app
from sleepy_app.config import Paths
from sleepy_app.media import lipsync
from sleepy_app.media.mouth_track import FPS, HOP, envelope


class MusicLipSyncTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        settings = {"SLEEPY_DATA_DIR": str(root), "SLEEPY_ADMIN_SECRET": "music-test",
                    "SLEEPY_ENV_FILE": str(root / "absent.env")}
        environment = patch.dict(os.environ, settings, clear=True)
        environment.start()
        self.addCleanup(environment.stop)
        paths = Paths.from_env()
        paths.data_file.write_text('{"music_files": []}', encoding="utf-8")
        app = create_app(paths)
        self.client = app.test_client()
        self.cache = app.extensions["sleepy_runtime"].media_service.lipsync

    def upload(self, name="雨天.MP3"):
        result = self.client.post(
            "/music/upload?secret=music-test", data={"file": (io.BytesIO(b"source"), name)}
        ).get_json()
        self.assertTrue(result["success"])
        self.assertFalse(result["file"]["hasLipSync"])
        self.assertIsNone(result["file"]["lipSyncVersion"])
        self.assertTrue(self.cache.wake.is_set())
        self.cache.wake.clear()
        return result["file"]["filename"]

    def test_versions_have_independent_media_and_guard_parent(self):
        parent = self.upload()
        def add(target, singer):
            return self.client.post("/music/upload?secret=music-test", data={
                "file": (io.BytesIO(b"alt"), "alt.mp3"), "title": "ignored", "artist": singer,
                "lyrics": (io.BytesIO(b"[00:00]new"), "song.lrc"), "isAiCover": "true", "versionOf": target,
            }).get_json()
        child = add(parent, "Singer")["file"]
        self.assertEqual(child["versionOf"], parent)
        for target, artist in [(parent, "singer"), (child["filename"], "other"), ("missing", "X"), (parent, "")]:
            self.assertFalse(add(target, artist).get("success"))
        self.client.post("/music/delete?secret=music-test", json={"filename": parent})
        a, b = self.client.get("/music/list").get_json()["music"]
        self.assertEqual(a["title"], b["title"])
        self.assertFalse(a["hasLyrics"])
        self.assertTrue(b["hasLyrics"] and b["isAiCover"])
        self.delete(child["filename"])
        self.delete(parent)

    def test_upload_ai_cover_metadata(self):
        for fields, expected in [({}, False), ({"isAiCover": "true"}, True), ({"isAiCover": "false"}, False)]:
            data = {"file": (io.BytesIO(b"source"), "song.mp3"), "artist": "七草日花", **fields}
            result = self.client.post("/music/upload?secret=music-test", data=data).get_json()
            self.assertIs(result["file"]["isAiCover"], expected)
        songs = self.client.get("/music/list").get_json()["music"]
        self.assertEqual([song["isAiCover"] for song in songs], [False, True, False])
        self.assertTrue(all(song["artist"] == "七草日花" for song in songs))

    def test_invalid_ai_cover_flag_is_rejected_before_saving(self):
        data = {"file": (io.BytesIO(b"source"), "song.mp3"), "isAiCover": "unknown"}
        self.client.post("/music/upload?secret=music-test", data=data)
        self.assertEqual(self.client.get("/music/list").get_json()["music"], [])
        self.assertFalse(self.cache.wake.is_set())

    def test_decoder_uses_bounded_arenas_without_modifying_server_environment(self):
        with patch.dict(os.environ, MALLOC_ARENA_MAX="4"), patch.object(subprocess, "Popen") as popen:
            proc = popen.return_value.__enter__.return_value
            proc.communicate.return_value = (bytes([1, 2]), b"")
            proc.returncode = 0
            self.assertEqual(lipsync.generate(Path("sample.mp3")), bytes([1, 2]))
            self.assertEqual(popen.call_args.kwargs["env"]["MALLOC_ARENA_MAX"], "1")
            self.assertEqual(os.environ["MALLOC_ARENA_MAX"], "4")

    def listing(self):
        return self.client.get("/music/list").get_json()["music"][0]

    def delete(self, name):
        response = self.client.post("/music/delete?secret=music-test", json={"filename": name})
        self.assertTrue(response.get_json()["success"])
        self.assertTrue(self.cache.wake.is_set())

    @patch.object(lipsync, "generate", return_value=b"\x00\x7f\xff")
    def test_upload_no_lyrics_read_cache_invalidate_and_delete(self, generate):
        name = self.upload()
        self.assertTrue(name.endswith(".mp3"))
        self.assertEqual(self.listing()["title"], "雨天")
        self.assertFalse(self.listing()["hasLyrics"])
        url = "/music/lipsync/" + name
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertFalse(self.cache.db.exists())
        generate.assert_not_called()
        self.assertEqual(self.cache.sync(), 0)
        self.assertEqual(self.cache.sync(), 0)
        generate.assert_called_once()
        item = self.listing()
        self.assertTrue(item["hasLipSync"])
        version = item["lipSyncVersion"]
        unversioned = self.client.get(url)
        self.assertEqual(unversioned.data, b"\x00\x7f\xff")
        self.assertEqual(unversioned.mimetype, "application/octet-stream")
        self.assertTrue(unversioned.cache_control.no_store)
        versioned = url + "?v=" + version
        response = self.client.get(versioned)
        self.assertEqual(response.data, unversioned.data)
        self.assertTrue(response.cache_control.immutable)
        cached = self.client.get(versioned, headers={"If-None-Match": response.headers["ETag"]})
        self.assertEqual(cached.status_code, 304)
        self.assertEqual(self.client.get("/music/lipsync/invalid/" + name).status_code, 404)
        self.assertNotIn(b"SQLite format", self.client.get("/music/.lipsync/tracks.sqlite3").data)
        (self.cache.music / name).write_bytes(b"replacement")
        self.assertFalse(self.listing()["hasLipSync"])
        self.assertEqual(self.client.get(url).status_code, 404)
        self.assertEqual(self.cache.sync(), 0)
        self.assertNotEqual(self.listing()["lipSyncVersion"], version)
        stale = self.client.get(versioned)
        self.assertEqual(stale.status_code, 404)
        self.assertTrue(stale.cache_control.no_store)
        self.delete(name)
        self.assertEqual(self.client.get(url).status_code, 404)
        self.cache.sync()
        with closing(sqlite3.connect(self.cache.db)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM tracks").fetchone()[0], 0)

    @patch.object(lipsync, "generate", side_effect=[ValueError("broken"), b"second", b"first", OSError()])
    def test_failure_does_not_block_queue_retry_survives_restart(self, generate):
        first, second = self.upload(), self.upload("B.mp3")
        self.assertEqual(self.cache.sync(), 1)
        self.assertEqual(self.cache.read(second)[1], b"second")
        restarted = lipsync.LipSync(self.cache.music, self.cache.data_file)
        self.assertEqual(restarted.sync(), 1)
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(restarted.sync(retry=True), 0)
        self.assertEqual(restarted.read(first)[1], b"first")
        self.delete(second)
        self.assertEqual(restarted.sync(force=True), 1)
        self.assertEqual(restarted.read(first)[1], b"first")

    def test_delete_during_work_never_publishes_track(self):
        name = self.upload()

        def delete_then_return(_):
            self.delete(name)
            return b"stale"

        with patch.object(lipsync, "generate", side_effect=delete_then_return):
            self.assertEqual(self.cache.sync(), 1)
        self.assertIsNone(self.cache.read(name))
        self.assertEqual(self.cache.versions(), {})

    def test_concurrent_worker_and_cli_single_generation_readers_not_blocked(self):
        name = self.upload()
        started, release = threading.Event(), threading.Event()

        def slow(_):
            started.set()
            self.assertTrue(release.wait(3))
            return b"shared"

        with ThreadPoolExecutor(2) as pool, patch.object(lipsync, "generate", side_effect=slow) as generate:
            first = pool.submit(self.cache.sync)
            self.assertTrue(started.wait(3))
            other = lipsync.LipSync(self.cache.music, self.cache.data_file)
            second = pool.submit(other.sync)
            self.assertIsNone(other.read(name))
            release.set()
            self.assertEqual(first.result(), 0)
            self.assertEqual(second.result(), 0)
            generate.assert_called_once()
            self.assertEqual(other.read(name)[1], b"shared")


@unittest.skipUnless(find_spec("imageio_ffmpeg") and find_spec("numpy"),
                     "install requirements-lipsync.txt for real audio analysis tests")
class AudioAnalysisTests(unittest.TestCase):
    def test_centre_pulses_rejected_at_sides_and_during_silence(self):
        import numpy as np
        tone = (np.sin(np.arange(HOP * FPS) * 2 * np.pi * 600 / 12000) * 16000).astype("<i2")
        silence = np.zeros_like(tone)
        left = np.concatenate([silence, tone, silence, tone, silence])
        right = np.concatenate([silence, -tone, silence, tone, silence])
        pcm = np.stack([left, right], axis=1).tobytes()
        frames = envelope(np, io.BytesIO(pcm))
        self.assertEqual(len(frames), 5 * FPS)
        self.assertEqual(max(frames[:2 * FPS]), 0)
        self.assertGreater(max(frames[3 * FPS:4 * FPS]), 200)
        self.assertEqual(max(frames[-10:]), 0)
        self.assertEqual(envelope(np, io.BytesIO(bytes(HOP * 4))), b"\0")

    def test_real_formats_and_legacy_extensionless_files(self):
        import imageio_ffmpeg
        with tempfile.TemporaryDirectory() as folder:
            for ext in ("mp3", "wav", "ogg", "aac", "m4a", "flac", ""):
                with self.subTest(ext=ext):
                    path = Path(folder) / "audio"
                    if not ext:
                        path.write_bytes(path.with_suffix(".mp3").read_bytes())
                    else:
                        path = path.with_suffix("." + ext)
                        subprocess.run(
                            [imageio_ffmpeg.get_ffmpeg_exe(), "-v", "error", "-f", "lavfi", "-i",
                             r"aevalsrc=sin(2*PI*600*t)*between(t\,0.3\,1):s=48000:d=2", str(path)],
                            timeout=10, check=True,
                        )
                    frames = lipsync.generate(path)
                    self.assertLessEqual(abs(len(frames) - 2 * FPS), 1)  # AAC encoder padding
                    self.assertGreater(max(frames), 128)
                    self.assertLess(max(frames[-10:]), 10)
            path.write_bytes(b"not audio")
            with self.assertRaises(ValueError):
                lipsync.generate(path)


if __name__ == "__main__":
    unittest.main()
