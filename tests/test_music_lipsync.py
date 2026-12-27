"""Music lip-sync API, incremental processing, and optional real codec coverage."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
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
from sleepy_app.media import lipsync, recording_cues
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

    def test_srt_upload_filters_credits_and_preserves_a_rest_on_the_existing_route(self):
        source = ("1\n00:00:00,000 --> 00:00:01,000\n作曲 : Example\n\n"
                  "2\n00:00:01,000 --> 00:00:02,250\nHello\n\n"
                  "3\n00:00:01,000 --> 00:00:02,250\n你好\n\n"
                  "4\n00:00:06,000 --> 00:00:07,000\nGoodbye\n")
        result = self.client.post("/music/upload?secret=music-test", data={
            "file": (io.BytesIO(b"sample"), "track.mp3"),
            "lyrics": (io.BytesIO(source.encode()), "track.SRT"),
        }).get_json()
        self.assertTrue(result["file"]["hasLyrics"])
        name = result["file"]["filename"]
        with self.client.get(f"/music/lyrics/{name}") as response:
            self.assertRegex(response.mimetype, "text/plain")
            self.assertEqual(response.get_data(as_text=True).splitlines(), [
                "[tonks-srt:1]", "[00:01.000]Hello", "[00:01.000]你好", "[00:02.250]",
                "[00:06.000]Goodbye", "[00:07.000]",
            ])
        self.assertTrue(self.client.get("/music/list").get_json()["music"][0]["hasLyrics"])
        self.assertTrue(self.cache.wake.is_set())

    def test_lyrics_write_failure_cleans_audio_and_cover_even_if_lyrics_path_is_invalid(self):
        open_file, remove_file = open, os.remove

        def fail_lyrics(func):
            def check(path, *args, **kwargs):
                if str(path).endswith(".lrc"):
                    raise OSError("inaccessible lyrics file")
                return func(path, *args, **kwargs)
            return check

        with patch("sleepy_app.media.service.open", fail_lyrics(open_file), create=True), \
                patch("sleepy_app.media.service.os.remove", fail_lyrics(remove_file)):
            result = self.client.post("/music/upload?secret=music-test", data={
                "file": (io.BytesIO(b"sample"), "track.mp3"),
                "lyrics": (io.BytesIO(b"[00:01]line"), "track.lrc"),
                "cover": (io.BytesIO(b"cover"), "cover.png"),
            }).get_json()
        self.assertEqual(result["code"], "server error")
        self.assertFalse(self.cache.wake.is_set())
        self.assertEqual(self.cache.names(), [])
        self.assertFalse(list(self.cache.music.glob("track*")))

    def test_bad_subtitles_do_not_register_partial_upload_or_queue_analysis(self):
        for body in (b"1\n00:00:01,000 --> 00:00:03,000\n[by:Editor]", b"not timed", b"x" * 2097153):
            result = self.client.post("/music/upload?secret=music-test", data={
                "file": (io.BytesIO(b"sample"), "track.mp3"),
                "lyrics": (io.BytesIO(body), "track.srt"),
                "cover": (io.BytesIO(b"cover"), "cover.png"),
            }).get_json()
            self.assertEqual(result["code"], "invalid lyrics")
            self.assertFalse(self.cache.wake.is_set())
            self.assertEqual(self.cache.names(), [])
            self.assertFalse(list(self.cache.music.glob("track*")))

    @patch.object(lipsync, "generate", return_value=b"\xff" * 96)
    def test_calibration_is_read_only_conditional_and_recording_specific(self, _):
        name = self.upload()
        path = self.cache.music / (name + ".lrc")
        raw = b'{"t":0}\n[00:01.000]A\n[00:01.000]B\n[00:03.000]C'
        path.write_bytes(raw)
        self.assertEqual(self.cache.sync(), 0)
        version = self.cache.versions()[name]
        override = (version, sha256(raw).hexdigest(), (1250, 3550))
        url = f"/music/lyrics/{name}"
        with patch.dict(recording_cues.RECORDINGS, {name: override}):
            with self.client.get(url) as response:
                self.assertEqual(response.get_data().splitlines(), [
                    b"[00:01.000]A", b"[00:01.000]B", b"[00:01.250]", b"[00:03.000]C", b"[00:03.550]",
                ])
                tag = response.headers["ETag"]
            self.assertEqual(path.read_bytes(), raw)
            with self.client.get(url, headers={"If-None-Match": tag}) as response:
                self.assertEqual(response.status_code, 304)
            path.write_bytes(raw + b"\n")
            with self.client.get(url) as response:
                self.assertEqual(response.get_data(), raw + b"\n")
            path.write_bytes(raw)
            (self.cache.music / name).write_bytes(b"changed track")
            with self.client.get(url) as response:
                self.assertEqual(response.get_data(), raw)

    def test_new_song_first_but_versions_do_not_move_the_parent(self):
        first = self.upload("one.mp3")
        second = self.upload("two.mp3")
        self.assertEqual(self.cache.names(), [second, first])
        self.client.post("/music/reorder?secret=music-test", json={"order": [first, second]})
        alt = self.recording("second singer", second)
        third = self.upload("three.mp3")
        sibling = self.recording("third singer", second)
        tracks = self.client.get("/music/list").get_json()["music"]
        self.assertEqual([r["filename"] for r in tracks if not r.get("versionOf")], [third, first, second])
        self.assertEqual([r["filename"] for r in tracks if r.get("versionOf") == second], [alt, sibling])
        # A stale tab only knows the first two originals.
        self.client.post("/music/reorder?secret=music-test", json={"order": [second, first, first, "gone"]})
        self.assertEqual(self.cache.names(), [third, second, first, alt, sibling])
        bad = self.client.post("/music/reorder?secret=music-test", json={"order": [None]})
        self.assertFalse(bad.get_json().get("success"))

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

    def recording(self, artist, parent=""):
        response = self.client.post("/music/upload?secret=music-test", data={
            "file": (io.BytesIO(artist.encode()), "song.mp3"), "artist": artist, "versionOf": parent,
            "cover": (io.BytesIO(b"cover"), "art.png"), "lyrics": (io.BytesIO(b"[00:00]line"), "line.lrc"),
            "isAiCover": "true" if parent else "false",
        }).get_json()
        self.assertTrue(response["success"])
        return response["file"]["filename"]

    def delete_version(self, group, target):
        return self.client.post("/music/delete?secret=music-test", json={
            "filename": target, "groupFilename": group,
        }).get_json()

    @patch.object(lipsync, "generate", return_value=b"\x00\x7f")
    def test_promote_version_preserves_order_files_and_mouth_tracks(self, generate):
        before, base, after = self.upload(), self.recording("original"), self.upload()
        alt = self.recording("second", base)
        sibling = self.recording("third", base)
        self.client.post("/music/reorder?secret=music-test", json={"order": [alt, before, base, after, sibling]})
        self.assertEqual(self.cache.sync(), 0)
        self.cache.wake.clear()
        result = self.delete_version(base, base)
        self.assertTrue(result["success"])
        self.assertEqual((result["deleted"], result["promoted"]), (base, alt))
        self.assertTrue(self.cache.wake.is_set())
        tracks = self.client.get("/music/list").get_json()["music"]
        self.assertEqual([t["filename"] for t in tracks], [before, alt, after, sibling])
        self.assertNotIn("versionOf", tracks[1])
        self.assertEqual(tracks[3]["versionOf"], alt)
        self.assertTrue(all(t["hasLyrics"] and t["hasCover"] and t["hasLipSync"] and t["isAiCover"]
                            for t in [tracks[1], tracks[3]]))
        for suffix in ("", ".lrc", ".cover.png"):
            self.assertFalse((self.cache.music / (base + suffix)).exists())
        self.assertIsNone(self.cache.read(base))
        self.assertEqual(self.cache.sync(), 0)
        self.assertEqual(generate.call_count, 5)
        self.assertFalse(self.delete_version(base, sibling)["success"])
        self.assertEqual(self.delete_version(alt, sibling)["deleted"], sibling)
        self.assertEqual(self.cache.names(), [before, alt, after])

    @patch.object(lipsync, "generate", side_effect=[bytes(241), bytes(360)])
    def test_duration_is_per_recording_in_a_single_query_and_survives_promotion(self, generate):
        parent = self.upload()
        child = self.recording("alternative", parent)
        self.assertIsNone(self.listing()["durationSeconds"])
        self.assertEqual(self.cache.sync(), 0)
        with patch.object(self.cache, "_read", wraps=self.cache._read) as read:
            tracks = self.client.get("/music/list").get_json()["music"]
            read.assert_called_once()
            self.assertIn("length(frames)", read.call_args.args[0])
        self.assertAlmostEqual(tracks[0]["durationSeconds"], 241 / 24)
        self.assertEqual(tracks[1]["durationSeconds"], 15)
        self.assertEqual(generate.call_count, 2)
        self.assertEqual(self.delete_version(parent, parent)["promoted"], child)
        self.assertEqual(self.listing()["durationSeconds"], 15)
        (self.cache.music / child).write_bytes(b"another recording")
        self.assertIsNone(self.listing()["durationSeconds"])

    @patch.object(lipsync, "generate", side_effect=ValueError("analysis failed"))
    def test_failed_analysis_allows_playback_without_estimate(self, generate):
        self.upload()
        self.assertEqual(self.cache.sync(), 1)
        item = self.listing()
        self.assertFalse(item["hasLipSync"])
        self.assertIsNone(item["durationSeconds"])
        generate.assert_called_once()

    def test_stale_unscoped_delete_cannot_remove_promoted_last_recording(self):
        base = self.recording("original")
        alt = self.recording("second", base)

        def remove(name, **flags):
            return self.client.post("/music/delete?secret=music-test", json={
                "filename": name, **flags,
            }).get_json()

        self.assertEqual(remove(base, single=True)["code"], "conflict")
        self.assertEqual(remove(alt, single=True)["code"], "conflict")
        self.assertFalse(remove(alt, single=True, groupFilename=base)["success"])
        self.assertEqual(self.delete_version(base, base)["promoted"], alt)
        self.assertEqual(remove(alt)["code"], "conflict")
        self.assertEqual(self.cache.names(), [alt])
        self.assertTrue((self.cache.music / alt).exists())
        self.assertNotIn("_promotedVersion", self.client.get("/music/list").get_json()["music"][0])
        self.assertTrue(remove(alt, single=True)["success"])
        self.assertEqual(self.cache.names(), [])

    def test_read_during_delete_cannot_discard_promotion(self):
        base = self.recording("original")
        alt = self.recording("second", base)
        store = self.client.application.extensions["sleepy_runtime"].d
        mkstemp = tempfile.mkstemp

        def read_before_write(*args, **kwargs):
            # A concurrent list request reloads the old file while save is in progress.
            store.load()
            return mkstemp(*args, **kwargs)

        with patch("sleepy_app.common.data.tempfile.mkstemp", side_effect=read_before_write) as create:
            result = self.delete_version(base, base)
        create.assert_called_once()
        self.assertEqual(result["promoted"], alt)
        self.assertFalse((self.cache.music / base).exists())
        self.assertEqual(self.cache.names(), [alt])
        self.assertNotIn("versionOf", self.listing())

    def test_readers_cannot_restore_old_group_during_promotion(self):
        runtime = self.client.application.extensions["sleepy_runtime"]
        base = self.recording("original")
        alt = self.recording("second", base)
        started = [threading.Event(), threading.Event()]

        def read(index):
            started[index].set()
            if not index:
                runtime.d.load()
                return runtime.d.data["music_files"]
            return runtime.d.dget("music_files")

        with ThreadPoolExecutor(max_workers=2) as pool:
            with runtime.write_lock:
                readers = [pool.submit(read, i) for i in range(2)]
                for event in started:
                    self.assertTrue(event.wait(5))
                # A listing begun before the replacement must observe the new
                # grouping once this transaction releases its lock.
                self.assertEqual(self.delete_version(base, base)["promoted"], alt)
                self.assertFalse(any(reader.done() for reader in readers))
            for reader in readers:
                tracks = reader.result(timeout=5)
                self.assertEqual([t["filename"] for t in tracks], [alt])
                self.assertNotIn("versionOf", tracks[0])
        self.assertFalse(self.delete_version(base, alt)["success"])
        self.assertTrue((self.cache.music / alt).exists())

    def test_version_deletion_checks_membership_admin_and_stale_last_take(self):
        base, other = self.recording("original"), self.upload()
        alt = self.recording("second", base)
        orphan = self.cache.music / "orphan.mp3"
        orphan.write_bytes(b"untouched")
        self.assertFalse(self.client.post("/music/delete", json={
            "filename": alt, "groupFilename": base,
        }).get_json()["success"])
        for group, name in [(base, other), (other, alt), (None, alt), ("", alt), (base, orphan.name),
                            (base, "../" + alt), (base, None), (base, base + ".lrc")]:
            self.assertFalse(self.delete_version(group, name)["success"])
        self.assertEqual(self.cache.names(), [other, base, alt])
        self.assertTrue(orphan.is_file())
        unrelated = self.cache.music / (alt + ".cover-sample.mp3")
        unrelated.write_bytes(b"other")
        result = self.delete_version(base, alt)
        self.assertEqual(result["deleted"], alt)
        self.assertIsNone(result["promoted"])
        self.assertTrue(unrelated.is_file())
        self.assertFalse(self.delete_version(base, base)["success"])
        self.assertEqual(self.cache.names(), [other, base])
        for suffix in ("", ".lrc", ".cover.png"):
            self.assertTrue((self.cache.music / (base + suffix)).is_file())
            self.assertFalse((self.cache.music / (alt + suffix)).exists())

    def test_bundled_cover_overrides_are_scoped_and_rollback_safe(self):
        primary, other = "a.mp3", "b.mp3"
        catalogue = {key: {"voice": "artist"} for key in (primary, other)}
        config = patch("sleepy_app.media.service.BUNDLED", catalogue)
        config.start()
        self.addCleanup(config.stop)
        runtime = self.client.application.extensions["sleepy_runtime"]
        runtime.d.dset("music_files", [{"filename": f, "title": f, "artist": "A"} for f in catalogue])
        alt = self.recording("alt", primary)
        def put(target, data=b"art", login=True, name="cover.webp"):
            return self.client.post("/music/cover/upload",
                headers={"X-Admin-Secret": "music-test"} if login else {},
                data={**target, "cover": (io.BytesIO(data), name)}).get_json()
        def get(url):
            with self.client.get(url) as result:
                self.assertEqual(result.status_code, 200)
                return result.get_data()

        dest = {"groupFilename": primary, "performanceId": "voice"}
        self.assertFalse(put(dest, login=False)["success"])
        for wrong in ({**dest, "performanceId": "missing"}, {"groupFilename": primary},
                      {**dest, "filename": primary}, {**dest, "groupFilename": alt},
                      {"filename": "../a.mp3"}, {"filename": primary, "performanceId": ""}):
            self.assertFalse(put(wrong)["success"])
        base = put({"filename": primary}, b"base")
        child = put({"filename": alt}, b"upload")
        first = put(dest, b"first")
        self.assertEqual(get(first["coverUrl"]), b"first")
        with self.client.get("/music/cover/b.mp3?performanceId=voice") as response:
            self.assertEqual(response.status_code, 404)
        with self.client.get("/music/cover/a.mp3?performanceId=other") as response:
            self.assertEqual(response.status_code, 404)
        other_cover = put({**dest, "groupFilename": other}, b"other")
        second = put(dest, b"second", name="cover.png")
        self.assertEqual(get(base["coverUrl"]), b"base")
        self.assertEqual(get(child["coverUrl"]), b"upload")
        self.assertEqual(get(other_cover["coverUrl"]), b"other")
        self.assertEqual(get(second["coverUrl"]), b"second")
        items = self.client.get("/music/list").get_json()["music"]
        self.assertEqual(items[0]["performanceCoverVersions"], {"voice": second["coverVersion"]})
        self.assertNotIn("_performanceCovers", items[0])
        self.assertNotIn("performanceCoverVersions", items[2])
        originals = set(self.cache.music.iterdir())
        self.assertFalse(put(dest, b"")["success"])
        self.assertFalse(put(dest, name="fake.html")["success"])
        with patch.object(runtime.d, "dset", side_effect=OSError("test write failed")):
            self.assertFalse(put(dest, b"failed")["success"])
        self.assertEqual(set(self.cache.music.iterdir()), originals)
        self.assertEqual(get(second["coverUrl"]), b"second")
        self.assertTrue(self.delete_version(primary, alt)["success"])
        self.assertFalse(list(self.cache.music.glob(alt + ".cover*")))

    def test_bundled_originals_protected_but_uploaded_versions_removable(self):
        for base in ["ECLIPSE_4a41e344.mp3", "xiaoban_de7cfddb.mp3"]:
            (self.cache.music / base).write_bytes(b"base")
            self.client.application.extensions["sleepy_runtime"].d.dset(
                "music_files", [{"filename": base, "title": "song", "artist": "original"}])
            alt = self.recording("another", base)
            self.assertFalse(self.delete_version(base, base)["success"])
            self.assertEqual(self.delete_version(base, alt)["deleted"], alt)
            result = self.client.post("/music/delete?secret=music-test", json={"filename": base})
            self.assertFalse(result.get_json()["success"])
            self.assertTrue((self.cache.music / base).is_file())
            self.assertEqual(self.cache.names(), [base])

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
        second = self.upload("B.mp3")
        first = self.upload()  # newest song is first in the analysis queue
        self.assertEqual(self.cache.names(), [first, second])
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
