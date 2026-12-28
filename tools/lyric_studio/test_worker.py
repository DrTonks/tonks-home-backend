"""Local CPU end-to-end test: real queue + WAV + CLI + fake (identity) separator."""

from contextlib import redirect_stderr, redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
import io
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from unittest.mock import patch

import numpy as np
import soundfile as sf

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
import worker
from sleepy_app.media.calibration import Calibration, Conflict


NAME = "song_01234567.wav"
TEXT = b"[ar:voice]\n[00:00.100]A\n[00:01.100]B\n"
FAKE = "test-only-do-not-forward"


class Cache:
    def __init__(self, root):
        self.music = root
        self.db = root / "unused"
        self.data_file = root / "playlist.json"

    def metadata(self):
        return {NAME: ("baseline", 2)}

    def names(self):
        return [NAME]

    def matches_version(self, name, version, *, strict=False):
        return (name, version) == (NAME, "baseline")


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def respond(self, raw):
        self.send_response(200)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self):
        h = self.server.test
        if self.headers.get("X-Admin-Secret") != FAKE or self.path != "/api/music/calibration":
            self.send_error(403)
            return
        data = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        h.actions.append(data["action"])
        if h.redirect:
            self.send_response(307)
            self.send_header("Location", "/dump")
            self.end_headers()
            return
        if h.stale and data["action"] == "submit":
            h.subtitles.write_bytes(TEXT + b"\n")
        try:
            result = dict(success=True, **h.queue.dispatch(data))
        except (Conflict, ValueError):
            result = dict(success=False, message=FAKE)
        self.respond(json.dumps(result).encode())

    def do_GET(self):
        h = self.server.test
        h.actions.append("GET")
        if self.headers.get("X-Admin-Secret"):
            h.forwarded = True
        path = self.path.split("?")[0]
        if path == "/api/music/lyrics/" + NAME:
            self.respond(b"wrong" if h.corrupt else h.subtitles.read_bytes())
        elif path == "/api/music/" + NAME:
            self.respond(h.audio.read_bytes())
        else:
            self.send_error(404)


class VocaliseTests(unittest.TestCase):
    def test_unmask_just_the_reviewed_lead_and_respect_new_timing(self):
        from calibrate import save_tracks

        data = dict(duration=4000, rows=[dict(start=1000, end=2000, lines=["one"]),
                                       dict(start=3000, end=4000, lines=["two"])],
                    extra=[dict(after=0, start=2200, end=2800, enabled=False)], mouth=[80] * 96)
        cue = [2250, 2750, "round"]
        self.assertFalse(worker.include_vocalises(data, []))
        data["performance"] = {"rows": [], "breaths": [[2200, 2300]]}
        self.assertFalse(worker.include_vocalises(data, [cue]))
        data["performance"]["breaths"] = []
        data["rows"][0]["end"] = 2500
        self.assertFalse(worker.include_vocalises(data, [cue]))
        data["rows"][0]["end"] = 2000
        self.assertTrue(worker.include_vocalises(data, [cue]))
        self.assertEqual(data["performance"]["vocalises"], [cue])
        self.assertEqual(data["extra"], [dict(after=0, start=2250, end=2750, enabled=True)])
        with tempfile.TemporaryDirectory() as root:
            save_tracks(data, Path(root))
            audio = (Path(root) / "preview.bin").read_bytes()
            self.assertEqual(audio[48:72], bytes(6) + bytes([80]) * 12 + bytes(6))


class WorkerTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name).resolve()
        self.work = root / "private"
        self.queue = Calibration(Cache(root))
        self.audio = root / NAME
        self.subtitles = root / (NAME + ".lrc")
        self.subtitles.write_bytes(TEXT)
        t = np.arange(32000) / 16000
        mask = ((.1 < t) & (t < .65)) | ((1.1 < t) & (t < 1.75))
        sf.write(self.audio, .4 * np.sin(t * 220 * 2 * np.pi) * mask, 16000)
        song = dict(filename=NAME, artist="voice")
        self.queue.mark_upload(song, TEXT)
        (root / "playlist.json").write_text(json.dumps({"music_files": [song]}))
        self.actions = []
        self.forwarded = self.redirect = self.stale = self.corrupt = False
        server = HTTPServer(("127.0.0.1", 0), Handler)
        server.test = self
        thread = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
        thread.start()
        self.addCleanup(server.server_close)
        self.addCleanup(thread.join, 2)
        self.addCleanup(server.shutdown)
        self.api = "http://127.0.0.1:%s/api" % server.server_port
        self.module = root / "mock.py"
        self.module.write_text(
            "import os\nassert 'SLEEPY_ADMIN_SECRET' not in os.environ\n"
            "SR=16000\ndef build(tag): return tag\ndef infer(m,x,o): return x\n"
        )

    def run_worker(self, *args):
        stream = io.StringIO()
        with patch.dict(os.environ, {worker.SECRET: FAKE}), redirect_stderr(stream), redirect_stdout(stream):
            status = worker.main(["--api", self.api, "--isolate", str(self.module),
                                  "--work", str(self.work), *args])
        self.assertNotIn(FAKE, stream.getvalue())
        self.assertFalse(self.forwarded)
        self.log = stream.getvalue()
        return status

    def test_single_job_then_idle(self):
        self.assertEqual(self.run_worker(), 0, self.log)
        self.assertEqual(self.actions, ["claim", "GET", "GET", "submit"])
        version, text, frames = self.queue.read(NAME)
        self.assertIn(version, self.log)
        self.assertTrue(text.startswith(b"[tonks-srt:1]"))
        self.assertEqual(len(frames), 48)
        self.assertFalse(any(frames[19:26]))
        self.assertTrue(any(frames[4:14]))
        self.assertEqual(self.subtitles.read_bytes(), TEXT)
        self.assertFalse(any(p.is_dir() for p in self.work.iterdir()))
        self.assertEqual(self.run_worker(), 0)
        self.assertIn("idle", self.log)

    def test_private_review_has_version_but_no_lease(self):
        self.assertEqual(self.run_worker("--review-all"), 0, self.log)
        self.assertIsNone(self.queue.read(NAME))
        job = self.queue.dispatch({"action": "list"})["jobs"][0]
        self.assertEqual(job["status"], "review")
        record = next(self.work.glob("*/source.json"))
        meta = json.loads(record.read_text())
        self.assertEqual(meta["submittedVersion"], job["version"])
        self.assertNotIn("lease", meta)
        self.assertNotIn(FAKE, record.read_text())
        self.assertTrue((record.parent / "studio/index.html").exists())

    def test_timing_warnings_do_not_hold_valid_results(self):
        self.subtitles.write_bytes(b"[00:00.100]A\n[00:01.900]B\n")
        song = dict(filename=NAME, artist="voice")
        self.queue.mark_upload(song, self.subtitles.read_bytes())
        self.queue.cache.data_file.write_text(json.dumps({"music_files": [song]}))
        self.assertEqual(self.run_worker(), 0, self.log)
        self.assertIn("校准提示", self.log)
        self.assertIn("active", self.log)
        self.assertIsNotNone(self.queue.read(NAME))
        self.assertEqual(self.actions, ["claim", "GET", "GET", "submit"])
        self.assertFalse(any(p.is_dir() for p in self.work.iterdir()))

    def test_reject_stale_submission_without_second_mutation(self):
        self.stale = True
        self.assertEqual(self.run_worker(), 1)
        self.assertEqual(self.actions[-1], "submit")
        self.assertIsNone(self.queue.read(NAME))

    def test_fingerprint_mismatch_does_not_read_audio(self):
        self.corrupt = True
        self.assertEqual(self.run_worker(), 1)
        self.assertEqual(self.actions, ["claim", "GET", "fail"])
        self.assertEqual(self.queue.dispatch({"action": "list"})["jobs"][0]["status"], "failed")

    def test_busy_and_pause_do_not_claim(self):
        self.work.mkdir()
        (self.work / "PAUSE").touch()
        self.assertEqual(self.run_worker(), 0)
        self.assertEqual(self.actions, [])
        with worker.exclusive(self.work), self.assertRaises(worker.WorkerError):
            self.run_worker()

    def test_origin_and_path_validation(self):
        self.redirect = True
        self.assertEqual(self.run_worker(), 1)
        self.assertEqual(self.actions, ["claim"])
        for url in ("http://example.org", "https://x@localhost", "https://example.org?q=1"):
            with self.assertRaises(worker.WorkerError):
                worker.Client(url, FAKE)
        job = self.queue.dispatch({"action": "claim"})["job"]
        for name in ("../song.wav", ".config", "one.mp3?a=b", "a%2f.wav"):
            with self.assertRaises(worker.WorkerError):
                worker.validate(dict(job, filename=name))


if __name__ == "__main__":
    unittest.main()
