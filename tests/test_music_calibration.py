"""Public reads remain reversible, private worker leases never cross recordings."""
from base64 import b64encode
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
import json
import os
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

from sleepy_app.app import create_app
from sleepy_app.config import Paths
from sleepy_app.media import calibration, lipsync, recording_cues

API = "/music/calibration"
ADMIN = {"X-Admin-Secret": "test-admin"}
LRC = "[ar:艺人]\n[00:01]A\n[00:01.025]译文\n[00:03]B\n"
PRECISE = "[tonks-srt:1]\n[ar:艺人]\n[00:01.000]A\n[00:01.000]译文\n[00:02.000]\n[00:03.000]B\n[00:04.000]\n"
MOUTH = bytes(24) + bytes([50]) * 24 + bytes(24) + bytes([150]) * 24
BASE = bytes([99]) * 96


class CalibrationTests(unittest.TestCase):
    def start_patch(self, patcher):
        patcher.start()
        self.addCleanup(patcher.stop)

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        settings = {"SLEEPY_DATA_DIR": tmp.name, "SLEEPY_ADMIN_SECRET": ADMIN["X-Admin-Secret"],
                    "SLEEPY_ENV_FILE": str(Path(tmp.name) / "absent.env")}
        self.start_patch(patch.dict(os.environ, settings, clear=True))
        self.start_patch(patch.object(lipsync, "generate", return_value=BASE))
        paths = Paths.from_env()
        paths.data_file.write_text('{"music_files":[]}', encoding="utf-8")
        self.app = create_app(paths)
        self.client = self.app.test_client()
        self.media = self.app.extensions["sleepy_runtime"].media_service
        self.cache = self.media.lipsync

    def post(self, action, **kwargs):
        with self.app.test_client() as client:
            res = client.post(API, json=dict(action=action, **kwargs), headers=ADMIN)
            self.assertEqual(res.status_code, 200)
            self.assertTrue(res.cache_control.no_store)
            return res.get_json()

    def upload(self, lrc=LRC, artist="artist", parent=""):
        data = {"artist": artist, "file": (BytesIO(b"clip"), "test.mp3"), "versionOf": parent}
        if lrc is not None:
            data["lyrics"] = BytesIO(lrc.encode()), "test.lrc"
        res = self.client.post("/music/upload", headers=ADMIN, data=data).get_json()
        self.assertTrue(res["success"])
        return res["file"]["filename"]

    def claim(self):
        self.assertEqual(self.cache.sync(), 0)
        return self.post("claim")["job"]

    def submit(self, job, **changes):
        body = {k: job[k] for k in ("filename", "version", "lease")}
        body.update(lyrics=PRECISE, frames=b64encode(MOUTH).decode(), review=False)
        body.update(changes)
        return self.post("submit", **body)

    def read(self, path, status=200):
        with self.client.get("/music/" + path) as res:
            self.assertEqual(res.status_code, status)
            return res.get_data()

    def test_yue_hint_round_trips_and_cannot_change_during_alignment(self):
        tag = "[language:yue]\n"
        name = self.upload(tag + LRC)
        job = self.claim()
        self.assertEqual(job["filename"], name)
        self.assertFalse(self.submit(job)["success"])
        precise = PRECISE.replace("[ar:", tag + "[ar:")
        self.assertEqual(self.submit(job, lyrics=precise)["status"], "active")
        self.assertEqual(self.read("lyrics/" + name).decode(), precise)

    def test_reviewed_vocalise_is_bound_to_audio_and_never_becomes_a_lyric(self):
        name = self.upload()
        cue = [2250, 2750, "round"]
        with patch.dict(calibration.VOCALISES, {sha256(self.read(name)).hexdigest(): [cue]}):
            job = self.claim()
            self.assertEqual(job["vocalises"], [cue])
            frames = MOUTH[:54] + bytes([99]) * 12 + MOUTH[66:]
            perf = {"rows": [], "breaths": [], "vocalises": [cue]}
            result = self.submit(job, performance=perf, frames=b64encode(frames).decode())
        route = "lyrics/" + name + "?v=" + result["version"]
        self.assertEqual(self.read(route).decode(), PRECISE)
        self.assertIn(b'"vocalises":[[2250,2750,"round"]]', self.read(route + "&performance=1"))
        self.assertEqual(self.read("lipsync/" + name + "?v=" + result["version"]), frames)

    def test_vocalises_cannot_reopen_an_arbitrary_gap(self):
        cue = [2250, 2750, "round"]
        frames = MOUTH[:54] + bytes([99]) * 12 + MOUTH[66:]
        for approved, solo, breaths, envelope in [
            ([], cue, [], frames),
            ([cue], [2250, 2750, "oval"], [], frames),
            ([cue], cue, [[2350, 2650]], frames),
            ([cue], cue, [], MOUTH),
            ([cue], cue, [], frames[:53] + bytes([99]) + frames[54:]),
            ([[1900, 2750, "round"]], [1900, 2750, "round"], [], frames),
        ]:
            body = dict(lyrics=PRECISE, frames=b64encode(envelope).decode(),
                        performance={"rows": [], "breaths": breaths, "vocalises": [solo]})
            with self.subTest(approved=approved, solo=solo), self.assertRaises(ValueError):
                calibration.validate_result(LRC.encode(), body, 96, approved)

    def test_voice_timeline_is_versioned_opt_in_and_not_inherited(self):
        name = self.upload()
        perf = {"rows": [[0, [[1100, 1600, "wide"]], [[1120, 1570]]]], "breaths": [[2400, 2580]]}
        review = self.submit(self.claim(), performance=perf, review=True)
        self.assertEqual(self.read("lyrics/" + name).decode(), LRC)
        token = self.post("approve", filename=name, version=review["version"])["version"]
        route = "lyrics/" + name + "?v=" + token
        self.assertEqual(self.read(route).decode(), PRECISE)
        self.assertEqual(self.read("lyrics/" + name + "?performance=1").decode(), PRECISE)
        self.assertIn(b"[tonks-voice-v1:", self.read(route + "&performance=1"))
        self.assertEqual(self.media.calibration.current_lyrics(name).decode(), PRECISE)
        self.post("disable", filename=name, version=token)
        self.read(route + "&performance=1", 404)

    def test_partial_voice_score_activates_without_muting_unscored_lines(self):
        perf = {"rows": [[0, [[1100, 1600, "wide"]], [[1120, 1570]]]], "breaths": []}
        body = dict(lyrics=PRECISE, frames=b64encode(MOUTH).decode(), review=False, performance=perf)
        text, frames, status = calibration.validate_result(LRC.encode(), body, 96)
        self.assertEqual(status, "active")
        self.assertEqual(frames, MOUTH)
        self.assertIn(b"[tonks-voice-v1:", text)
        self.assertEqual(calibration.source_timeline(text), PRECISE)
        for interval in [[1300, 1400], [3000, 3220]]:
            perf["breaths"] = [interval]
            with self.assertRaises(ValueError):
                calibration.validate_result(LRC.encode(), body, 96)

    def test_voice_rejects_stale_positions_or_unexpected_payloads(self):
        for value in [False, "open", "neutral", -1, 8, "closed"]:
            row = [[1000, 2100 if value == "open" else 1500, value]]
            if value == "closed":
                row.append([1100, 1200, value])
            with self.assertRaises(ValueError):
                calibration.validate_result(LRC.encode(), dict(
                    lyrics=PRECISE, frames=b64encode(MOUTH).decode(),
                    performance={"rows": [[0, row, []]], "breaths": []}), 96)

    def test_replacement_fails_closed_when_precise_lyrics_cannot_be_verified(self):
        name = self.upload()
        self.assertEqual(self.submit(self.claim())["status"], "active")

        def replace():
            with patch.object(self.media, "_validate_replacement", return_value=True):
                return self.client.post("/music/replace", headers=ADMIN, data={
                    "filename": name, "groupFilename": name, "file": (BytesIO(b"new"), "take.mp3")
                }).get_json()

        for path in (self.media.calibration.db, self.cache.db):
            db = sqlite3.connect(path)
            try:
                db.execute("BEGIN EXCLUSIVE")
                self.assertFalse(replace()["success"])
            finally:
                db.close()
            self.assertEqual(self.cache.names(), [name])
            self.assertEqual(self.read("lyrics/" + name).decode(), PRECISE)
            self.assertEqual(self.read("lipsync/" + name), MOUTH)
        new = replace()["filename"]
        self.assertEqual(self.read("lyrics/" + new).decode(), PRECISE)
        self.assertEqual(self.claim()["filename"], new)

    def test_worker_activation_disable_and_private_job_fields(self):
        name = self.upload()
        self.assertEqual(self.post("list")["jobs"][0]["status"], "waiting")
        self.assertIsNone(self.post("claim")["job"])
        job = self.claim()
        base = self.cache.versions()[name]
        self.assertEqual(job["frameCount"], len(BASE))
        self.assertEqual(job["audioSha256"], sha256(self.read(name)).hexdigest())
        self.assertEqual(job["lyricsSha256"], sha256(self.read("lyrics/" + name)).hexdigest())
        self.assertNotIn("lease", self.post("list")["jobs"][0])
        self.assertNotIn("_calibrationSource", self.read("list").decode())
        self.assertNotIn(job["lease"], self.read("list").decode())
        self.assertIsNone(self.post("claim")["job"])
        self.assertEqual(self.submit(job, lease="bogus")["code"], "conflict")
        active = self.submit(job)
        self.assertEqual(active["status"], "active")
        self.assertEqual(self.submit(job)["code"], "conflict")
        version = json.loads(self.read("list"))["music"][0]["lipSyncVersion"]
        self.assertEqual(version, active["version"])
        self.assertEqual(json.loads(self.read("list"))["music"][0]["lyricsVersion"], version)
        self.assertNotEqual(base, version)
        self.read(f"lipsync/{name}?v={base}", 404)
        self.assertEqual(self.read(f"lipsync/{name}?v={version}"), MOUTH)
        self.assertEqual(self.read(f"lyrics/{name}?v={version}").decode(), PRECISE)
        self.read(f"lyrics/{name}?v={base}", 404)
        self.assertEqual(self.read("lyrics/" + name).decode(), PRECISE)
        self.assertEqual((self.cache.music / (name + ".lrc")).read_text(encoding="utf-8"), LRC)
        self.assertEqual(self.cache.read(name)[1], BASE)
        self.assertEqual(self.post("disable", filename=name, version=version)["status"], "disabled")
        self.assertIsNone(self.post("claim")["job"])
        self.assertNotIn("lyricsVersion", json.loads(self.read("list"))["music"][0])
        stale = self.client.get(f"/music/lyrics/{name}?v={version}")
        self.assertEqual(stale.status_code, 404)
        self.assertTrue(stale.cache_control.no_store)
        self.assertEqual(self.read(f"lyrics/{name}?source={version}").decode(), LRC)
        self.read(f"lipsync/{name}?v={version}", 404)
        self.assertEqual(self.read(f"lipsync/{name}?v={base}"), BASE)
        self.assertEqual(self.read("lyrics/" + name).decode(), LRC)

    def test_lease_conflict_and_review_workflow(self):
        name = self.upload()
        self.cache.sync()
        with ThreadPoolExecutor(max_workers=4) as pool:
            jobs = [item["job"] for item in pool.map(self.post, ["claim"] * 4) if item["job"]]
        self.assertEqual(len(jobs), 1)
        old = jobs[0]
        with patch.object(calibration.time, "time", return_value=old["leaseUntil"] + 5):
            self.assertEqual(self.submit(old)["code"], "conflict")
            new = self.post("claim")["job"]
        self.assertNotEqual(old["version"], new["version"])
        self.assertNotEqual(old["lease"], new["lease"])
        self.assertEqual(self.submit(old)["code"], "conflict")
        result = self.submit(new, review=True)
        self.assertEqual(result["status"], "review")
        self.assertEqual(self.read("lipsync/" + name), BASE)
        self.assertEqual(self.read("lyrics/" + name).decode(), LRC)
        first = result["version"]
        self.assertEqual(self.post("retry", filename=name, version=first)["status"], "pending")
        second = self.submit(self.claim(), review=True)["version"]
        self.assertNotEqual(first, second)
        self.assertEqual(self.post("approve", filename=name, version=first)["code"], "conflict")
        self.assertEqual(self.post("approve", filename=name, version=second)["status"], "active")
        self.assertEqual(self.read("lipsync/" + name), MOUTH)

    def test_only_new_solo_recordings_are_queued(self):
        legacy = self.upload()
        songs = json.loads(self.cache.data_file.read_bytes())["music_files"]
        songs[0].pop("_calibrationSource")
        self.cache.data_file.write_text(json.dumps({"music_files": songs}), encoding="utf-8")
        self.upload(None)
        self.upload(artist="七草日花,阿肆")
        self.upload("[ar:甲，乙]\n[00:00]A")
        self.upload("[tonks-duet-v1:e30=]\n" + LRC)
        self.upload("[offset:+32]\n" + LRC)
        fixed = self.upload()
        self.start_patch(patch.dict(recording_cues.RECORDINGS, {fixed: ("v", "hash", ())}))
        child = self.upload(artist="different", parent=legacy)
        job = self.claim()
        self.assertEqual(job["filename"], child)
        self.assertIsNone(self.post("claim")["job"])
        self.assertEqual(self.submit(job, filename=legacy)["code"], "conflict")
        current = {j["filename"]: j for j in self.post("list")["jobs"]}
        self.assertEqual(set(current), {child, legacy})
        self.assertEqual(current[legacy]["status"], "available")
        self.assertEqual(self.post("enqueue", filename=legacy, version=current[legacy]["version"])["status"], "pending")
        self.assertEqual(self.claim()["filename"], legacy)

    def test_imported_legacy_and_multi_singer_tracks_are_never_worker_jobs(self):
        engine = self.media.calibration
        names = ["mp3_e3fcbef8", "ECLIPSE_4a41e344.mp3", "pair.mp3", "artists.mp3"]
        songs = []
        for name in names:
            (self.cache.music / name).write_bytes(b"audio")
            raw = LRC.replace("艺人", "甲,乙") if name == "artists.mp3" else LRC
            (self.cache.music / (name + ".lrc")).write_text(raw, encoding="utf-8")
            songs.append(dict(filename=name, artist="甲,乙" if name == "pair.mp3" else "artist",
                              _calibrationSource=engine.manual_source(name)))
        self.cache.data_file.write_text(json.dumps({"music_files": songs}), encoding="utf-8")
        self.assertIsNone(self.claim())  # Even a stale auto-enqueue marker grants no lease.
        self.assertEqual(self.post("list")["jobs"], [])
        bases = self.cache.versions()
        with sqlite3.connect(engine.db) as db:
            for name in names:
                source = engine.manual_source(name)
                self.assertIsNotNone(source)
                db.execute("INSERT INTO jobs VALUES (?,?,?,?,?,NULL,NULL,?,?)",
                           (name, source, bases[name], "a"*32, "pending", PRECISE.encode(), MOUTH))
        db.close()
        self.assertIsNone(self.claim())  # A leftover pending row must not bypass eligibility.
        with sqlite3.connect(engine.db) as db:
            db.execute("UPDATE jobs SET status='active'")
        db.close()
        self.assertEqual({j["filename"] for j in self.post("list")["jobs"]}, set(names))
        self.assertEqual(engine.versions(self.cache.metadata()), dict.fromkeys(names, "a"*32))
        for name in names:
            with self.subTest(name=name):
                self.assertEqual(self.read(f"lipsync/{name}?v=" + "a"*32), MOUTH)
                self.assertEqual(self.read(f"lyrics/{name}?v=" + "a"*32), PRECISE.encode())
                self.assertIsNone(engine.read(name, "other-base"))
                self.assertEqual(self.post("disable", filename=name, version="b"*32)["code"], "conflict")
                disabled = self.post("disable", filename=name, version="a"*32)
                self.assertEqual(disabled["status"], "disabled")
                for action in ("retry", "enqueue"):
                    self.assertEqual(self.post(action, filename=name, version=disabled["version"])["code"],
                                     "conflict")
                self.assertEqual(self.read("lipsync/" + name), BASE)
                self.read(f"lyrics/{name}?v=" + "a"*32, 404)
        self.assertIsNone(self.claim())
        self.assertEqual(self.post("list")["jobs"], [])

    def test_manual_source_does_not_admit_arbitrary_paths_or_embedded_duets(self):
        engine = self.media.calibration
        for invalid in ("mp3_abcd", "mp3_zzzzzzzz", "../mp3_e3fcbef8", "mp3_12345678.tmp", None):
            with patch.object(calibration, "fingerprint", return_value="fake") as probe:
                self.assertIsNone(engine.manual_source(invalid))
                probe.assert_not_called()
        name = "mp3_12345678"
        (self.cache.music / name).write_bytes(b"audio")
        path = self.cache.music / (name + ".lrc")
        path.write_bytes(LRC.encode())
        self.assertIsNone(engine.source(name))
        source = engine.manual_source(name)
        self.assertIsNotNone(source)
        with patch.object(calibration, "_lyric_policy", side_effect=AssertionError("reparsed lyrics")):
            self.assertEqual(engine.manual_source(name), source)
        path.write_bytes(("[tonks-duet-v1:e30=]\n" + LRC).encode())
        self.assertIsNone(engine.manual_source(name))
        path.write_bytes(("[offset:12]\n" + LRC).encode())
        self.assertIsNone(engine.manual_source(name))
        path.write_bytes(PRECISE.encode())
        self.assertNotEqual(engine.manual_source(name), source)

    def test_replacement_or_deletion_invalidates_pair_and_claim(self):
        name = self.upload()
        job = self.claim()
        active = self.submit(job)
        (self.cache.music / (name + ".lrc")).write_bytes(b"[00:01.000]changed")
        self.assertEqual(self.read("lyrics/" + name), b"[00:01.000]changed")
        self.assertEqual(self.read("lipsync/" + name), BASE)
        self.assertEqual(self.post("disable", filename=name, version=active["version"])["code"], "conflict")
        self.assertIsNone(self.claim())
        other = self.upload()
        pending = self.claim()
        (self.cache.music / other).write_bytes(b"other source")
        self.assertEqual(self.submit(pending)["code"], "conflict")
        self.assertIsNone(self.claim())
        fresh = self.upload()
        lease = self.claim()
        self.assertTrue(self.client.post("/music/delete", headers=ADMIN, json={"filename": fresh}).get_json()["success"])
        self.assertEqual(self.submit(lease)["code"], "conflict")
        self.assertNotIn(fresh, [j["filename"] for j in self.post("list")["jobs"]])

    def test_validation_fail_retry_and_no_partial_writes(self):
        name = self.upload()
        job = self.claim()
        for wrong in [dict(lyrics=PRECISE.replace("译文", "改写")),
                      dict(lyrics=PRECISE.replace("艺人", "无")),
                      dict(lyrics=PRECISE.replace("02.000", "03.100")),
                      dict(lyrics=PRECISE.replace("04.000", "04.250")),
                      dict(lyrics=PRECISE.replace("[00:04.000]", "")),
                      dict(lyrics=PRECISE.replace("A", "[00:00.200]A")),
                      dict(lyrics="text"), dict(review="no"), dict(frames="junk!"),
                      dict(frames=b64encode(bytes(96)).decode()),
                      dict(frames=b64encode(BASE).decode()),
                      dict(frames=b64encode(MOUTH[:-2]).decode())]:
            with self.subTest(fields=list(wrong)):
                self.assertEqual(self.submit(job, **wrong)["code"], "bad request")
        self.assertEqual(self.read("lipsync/" + name), BASE)
        self.assertEqual(self.read("lyrics/" + name).decode(), LRC)
        fail = self.post("fail", filename=name, version=job["version"], lease=job["lease"])
        self.assertEqual(fail["status"], "failed")
        self.assertIsNone(self.claim())
        self.assertEqual(self.post("retry", filename=name, version=fail["version"])["status"], "pending")
        self.assertEqual(self.submit(self.claim(), frames=b64encode(MOUTH[:-1]).decode())["status"], "active")
        self.assertEqual(self.read("lipsync/" + name), MOUTH[:-1] + b"\0")

    def test_silent_cues_do_not_force_manual_approval(self):
        self.upload()
        job = self.claim()
        quiet = b64encode(MOUTH[:72] + bytes(24)).decode()
        self.assertEqual(self.submit(job, frames=quiet)["status"], "active")

    def test_legacy_omission_does_not_publish(self):
        body = dict(lyrics=PRECISE, frames=b64encode(MOUTH).decode())
        self.assertEqual(calibration.validate_result(LRC.encode(), body, 96)[2], "review")

    def test_reject_large_drift_but_allow_nearby_joins(self):
        self.upload()
        job = self.claim()
        for stamp, expected in [("01.900", "bad request"), ("02.500", "active")]:
            candidate = PRECISE.replace("[00:02.000]\n[00:03.000]", f"[00:{stamp}]")
            result = self.submit(job, lyrics=candidate)
            self.assertEqual(result.get("status") or result.get("code"), expected)

    def test_cannot_erase_or_shorten_explicit_rests_from_either_side(self):
        name = self.upload(lrc=PRECISE)
        job = self.claim()
        dropped = PRECISE.replace("[00:02.000]\n", "")
        filled = b64encode(MOUTH[:48] + bytes([60]) * 24 + MOUTH[72:]).decode()
        for candidate, frames in [
            (dropped, MOUTH),
            (dropped, None),
            (PRECISE.replace("02.000", "02.500"), MOUTH),
            (PRECISE.replace("03.000", "02.200"), MOUTH),
        ]:
            with self.subTest(lyrics=candidate, silent=frames is not None):
                result = self.submit(job, lyrics=candidate, frames=b64encode(frames).decode() if frames else filled)
                self.assertEqual(result.get("code"), "bad request")
        self.assertEqual(self.read("lipsync/" + name), BASE)
        self.assertEqual(self.submit(job)["status"], "active")

    def test_legacy_timed_credits_filtered_only_for_calibration(self):
        name, credit_only = self.upload(), self.upload()
        # Simulate a library from before upload-time filtering and automatic jobs.
        songs = json.loads(self.cache.data_file.read_bytes())["music_files"]
        for song in songs:
            song.pop("_calibrationSource")
        self.cache.data_file.write_text(json.dumps({"music_files": songs}), encoding="utf-8")
        credits = "[00:00.100]Composer: old\n[00:00.250]作词：某人\n"
        source = (credits + LRC).encode()
        path = self.cache.music / (name + ".lrc")
        path.write_bytes(source)
        (self.cache.music / (credit_only + ".lrc")).write_bytes(credits.encode())
        self.assertIsNone(self.claim())
        jobs = self.post("list")["jobs"]
        self.assertEqual([(j["filename"], j["status"]) for j in jobs], [(name, "available")])
        self.assertEqual(self.post("enqueue", filename=name, version=jobs[0]["version"])["status"], "pending")
        job = self.claim()
        self.assertEqual(job["lyricsSha256"], sha256(source).hexdigest())
        self.assertEqual(self.read("lyrics/" + name), source)
        active = self.submit(job)
        self.assertEqual(active["status"], "active")
        self.assertEqual(self.read("lyrics/" + name), PRECISE.encode())
        self.assertEqual(path.read_bytes(), source)
        self.assertEqual(self.post("disable", filename=name, version=active["version"])["status"], "disabled")
        self.assertEqual(self.read("lyrics/" + name), source)

    def test_private_only_and_bounded_json(self):
        for action in ("list", "claim", "submit", "fail", "retry", "disable", "approve", "enqueue"):
            res = self.client.post(API, json={"action": action})
            self.assertEqual(res.get_json()["code"], "not authorized")
        for raw in (b"bad", b"[]", b"{}", b"x" * (calibration.MAX_BODY + 1)):
            res = self.client.post(API, headers=ADMIN, content_type="application/json", data=raw)
            self.assertEqual(res.get_json()["code"], "bad request")
        self.assertFalse(self.media.calibration.db.exists())
