"""The offline import works once and does not participate in later CRUD."""
from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

from scripts.migrate_bundled_music import migrate
from sleepy_app.media.lipsync import LipSync


class ImportTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.assets = root = Path(directory.name)
        self.cache = LipSync(root / "music", root / "data.json")
        self.cache.music.mkdir()
        self.parent = self.cache.music / "song.mp3"
        self.parent.write_bytes(b"original")
        (self.cache.music / "song.mp3.lrc").write_bytes(b"[00:01]original")
        self.cover = self.cache.music / "song.mp3.cover-123.png"
        self.cover.write_bytes(b"override")
        self.track = dict(filename="song.mp3", title="title", artist="one",
                          _performanceCovers={"two": self.cover.name})
        self.cache.data_file.write_text(json.dumps(dict(music_files=[self.track])), encoding="utf-8")
        files = {"other.mp3": b"audio", "face.bin": b"frames", "cover.jpg": b"photo"}
        for name, body in files.items():
            (root / name).write_bytes(body)
        take = dict(id="two", artist="two", isAiCover=True, audio="other.mp3",
                    mouth="face.bin", cover="cover.jpg")
        package = dict(legacyAi=["song.mp3"], groups={"song.mp3": [take]},
                       sha256={n: sha256(b).hexdigest() for n, b in files.items()})
        self.manifest = root / "manifest.json"
        self.manifest.write_text(json.dumps(package), encoding="utf-8")

    def run_import(self, apply=True):
        return migrate(self.cache, self.assets, apply=apply, manifest=self.manifest)

    def test_preview_apply_delete_and_retry(self):
        before = self.cache.data_file.read_bytes()
        self.assertEqual(len(self.run_import(False)), 2)
        self.assertEqual(before, self.cache.data_file.read_bytes())
        self.assertFalse(self.cache.db.exists())
        with patch("scripts.migrate_bundled_music.Calibration.read", return_value=("v", b"timed", b"base")):
            self.assertEqual(len(self.run_import()), 2)
        data = json.loads(self.cache.data_file.read_bytes())
        parent, child = data["music_files"]
        self.assertTrue(parent["isAiCover"])
        self.assertNotIn("_performanceCovers", parent)
        self.assertEqual(child["recordingId"], "bundled:song.mp3:two")
        self.assertEqual(child["versionOf"], "song.mp3")
        self.assertTrue(child["isAiCover"])
        name = child["filename"]
        self.assertEqual((self.cache.music / name).read_bytes(), b"audio")
        self.assertEqual((self.cache.music / (name + ".lrc")).read_bytes(), b"timed")
        self.assertEqual(self.cache.read(name)[1], b"frames")
        self.assertNotEqual(child["cover"], self.cover.name)
        self.assertEqual((self.cache.music / child["cover"]).read_bytes(), b"override")
        data["music_files"].remove(child)
        self.cache.data_file.write_text(json.dumps(data), encoding="utf-8")
        (self.assets / "other.mp3").unlink()
        self.assertEqual(self.run_import(), [])
        self.assertEqual(self.cache.names(), ["song.mp3"])

    def test_stem_survives_cache_rebuild_only_while_audio_matches(self):
        self.run_import()
        name = self.cache.names()[1]
        with patch("sleepy_app.media.lipsync.generate", return_value=b"mix"):
            self.cache.sync(force=True)
            self.assertEqual(self.cache.read(name)[1], b"frames")
            (self.cache.music / name).write_bytes(b"different audio")
            self.cache.sync(force=True)
            self.assertEqual(self.cache.read(name)[1], b"mix")

    def test_changed_audio_stops_before_writing(self):
        (self.assets / "other.mp3").write_bytes(b"wrong file")
        with self.assertRaisesRegex(ValueError, "Wrong asset"):
            self.run_import()
        self.assertFalse(self.cache.db.exists())
        self.assertEqual(self.cache.names(), ["song.mp3"])

    def test_failed_publish_preserves_original_and_can_retry(self):
        before = self.cache.data_file.read_bytes()
        paths = {p for p in self.cache.music.iterdir() if p.is_file()}
        with patch("scripts.migrate_bundled_music.data.save", side_effect=OSError("full")):
            with self.assertRaises(OSError):
                self.run_import()
        self.assertEqual(before, self.cache.data_file.read_bytes())
        self.assertEqual({p for p in self.cache.music.iterdir() if p.is_file()}, paths)
        self.assertEqual(len(self.run_import()), 2)
        self.assertEqual(self.run_import(), [])
