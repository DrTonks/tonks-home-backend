"""Offline regressions for lyric clocks, vocal boundaries and exported tracks."""

from pathlib import Path
import sys
import tempfile
import unittest

import numpy as np
import soundfile as sf

# The standalone CLI imports its helpers from the script directory.
sys.path.insert(0, str(Path(__file__).resolve().parent))
import calibrate
import clocks
import energy
from sleepy_app.media.lyrics import normalize_lyrics


def cue(start, end, *lines):
    return {"start": start, "end": end, "lines": list(lines)}


class ClockTests(unittest.TestCase):
    def test_transfer_preserves_original_columns_and_order(self):
        source = [
            cue(100, 600, "Our neighbours", "邻居"),
            cue(600, 1300, "wave.", "挥手。"),
            cue(1400, 1700, "晚风", "Evening"),
            cue(1700, 2200, "吹来", "breeze"),
        ]
        guide = [cue(250, 1200, "OUR NEIGHBORS WAVE"), cue(1600, 2400, "晚风吹来！")]
        merged = clocks.transfer(source, guide)
        self.assertEqual(
            merged,
            [
                dict(
                    cue(250, 1200, "Our neighbours wave.", "邻居挥手。"),
                    sourceStart=100,
                    sourceEnd=1300,
                    match=1.0,
                ),
                dict(
                    cue(1600, 2400, "晚风吹来", "Evening breeze"),
                    sourceStart=1400,
                    sourceEnd=2200,
                    match=1.0,
                ),
            ],
        )
        self.assertEqual(source[0]["lines"], ["Our neighbours", "邻居"])

    def test_transfer_rejects_wrong_recording_or_unmatched_lines(self):
        first, last = cue(0, 500, "rain"), cue(500, 1000, "snow")
        with self.assertRaises(ValueError):
            clocks.transfer([first, last], [first, cue(600, 1000, "晴空")])
        with self.assertRaises(ValueError):
            clocks.transfer([first], [first, last])


class BoundaryTests(unittest.TestCase):
    def test_short_last_syllable_is_not_silently_discarded(self):
        rows = energy.propose(
            [cue(0, 5000, "hold on")], [(0, 4000), (4500, 4900)], [None], np.ones(500)
        )
        self.assertGreaterEqual(rows[0]["end"], 4900)
        self.assertIn("核对尾字", rows[0]["flags"])

    def test_early_voice_does_not_overwrite_an_explicit_rest(self):
        rows = [cue(100, 1900, "one"), cue(2300, 5000, "two")]
        edits = energy.propose(rows, [(100, 1000), (2000, 4900)], [None, None], np.ones(500))
        self.assertLessEqual(edits[0]["end"], 1900)
        self.assertEqual(edits[1]["start"], 2300)

    def test_long_silence_outweighs_a_late_alignment_hint(self):
        rms = np.zeros(1200)
        rms[10:320] = 1
        rms[800:940] = 1
        runs = energy.islands(rms)
        rows = energy.propose([cue(100, 12000, "first")], runs, [(100, 11700)], rms)
        self.assertEqual(rows[0]["end"], 3200)
        self.assertEqual(
            energy.extras(rows, runs, 12000), [dict(after=0, start=8000, end=9400, enabled=False)]
        )

    def test_sustained_note_survives_a_short_dip_and_an_early_hint(self):
        rms = np.ones(1300)
        rms[650:660] = 0
        runs = energy.islands(rms)
        self.assertEqual(runs, [(0, 13000)])
        (row,) = energy.propose([cue(0, 13000, "hold")], runs, [(100, 3000)], rms)
        self.assertEqual(row["end"], 13000)
        self.assertTrue(row["flags"])  # Long notes need a human listen.


class TrackTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def text_file(self, name, text, encoding="utf-8"):
        path = self.root / name
        path.write_text(text, encoding=encoding)
        return path

    def tone(self, name, duration, *spans, stereo=False):
        # At 16 kHz an integer millisecond holds exactly 16 samples.
        x = np.zeros(duration * 16, dtype=np.float32)
        for start, end in spans:
            t = np.arange((end - start) * 16) / 16000
            x[start * 16 : end * 16] = 0.5 * np.sin(2 * np.pi * 330 * t)
        path = self.root / name
        sf.write(path, np.column_stack((x, -x)) if stereo else x, 16000)
        return path

    def test_repeated_lrc_timestamps_and_explicit_stops(self):
        path = self.text_file(
            "lyrics.lrc",
            (
                "[offset:0]\n[00:00.3][00:02.02]Hello\n"
                "[00:00.300]你好\n[00:01.200]\n[00:02.800]\n"
            ),
        )
        self.assertEqual(
            clocks.read(path, 4000), [cue(300, 1200, "Hello", "你好"), cue(2020, 2800, "Hello")]
        )

    def test_plain_lrc_groups_nearby_translations_from_the_first_timestamp(self):
        path = self.text_file(
            "lyrics.lrc",
            "[00:01.020]你好\n[00:01.000]Hello\n[00:01.049]こんにちは\n[00:01.050]Next",
        )
        self.assertEqual(
            clocks.read(path, 2000),
            [cue(1000, 1050, "Hello", "你好", "こんにちは"), cue(1050, 2000, "Next")],
        )

    def test_short_rest_and_precise_lrc_disable_translation_tolerance(self):
        plain = self.text_file("plain.lrc", "[00:01.000]A\n[00:01.010]\n[00:01.020]B")
        exact = self.text_file(
            "exact.lrc", "[tonks-srt:1]\n[00:01.000]A\n[00:01.020]B\n[00:01.020]乙", "utf-8-sig"
        )
        self.assertEqual(clocks.read(plain, 2000), [cue(1000, 1010, "A"), cue(1020, 2000, "B")])
        self.assertEqual(clocks.read(exact, 2000), [cue(1000, 1020, "A"), cue(1020, 2000, "B", "乙")])

    def test_coincident_srt_translations_are_grouped_but_overlap_is_rejected(self):
        first = "1\n00:00:00,300 --> 00:00:01,500\nHello\n\n"
        for start in ("00:00:00,300", "00:00:01,200"):
            with self.subTest(start=start):
                path = self.text_file(
                    "lyrics.srt", first + f"2\n{start} --> 00:00:01,500\n你好\n", "utf-16"
                )
                if start == "00:00:00,300":
                    self.assertEqual(clocks.read(path, 3000), [cue(300, 1500, "Hello", "你好")])
                else:
                    with self.assertRaises(ValueError):
                        clocks.read(path, 3000)

    def test_no_blank_out_of_range_duet_or_shifted_lyrics(self):
        for text in ("", "[00:00.4]\n", "[00:00.3]作曲：甲", "[00:02.0]late"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                clocks.read(self.text_file("empty.lrc", text), 2000)
        for tag in ("[tonks-duet-v1:opaque]", "[offset:+40]", "[offset:-005]", "[OFFSET:+050]"):
            with self.subTest(tag=tag), self.assertRaises(ValueError):
                clocks.read(self.text_file("unsafe.lrc", tag + "\n[00:00.100]Hello"), 2000)

    def test_silence_and_different_recordings_fail(self):
        lyric = self.text_file("song.lrc", "[00:00.100]Hello")
        silent = self.tone("silent.wav", 2000)
        with self.assertRaises(ValueError):
            calibrate.analyze(silent, silent, lyric)
        lead = self.tone("lead.wav", 2000, (100, 1500))
        for duration in (1850, 2150):
            mix = self.tone("mix.wav", duration, (0, duration))
            with self.subTest(duration=duration), self.assertRaises(ValueError):
                calibrate.analyze(mix, lead, lyric)

    def test_small_duration_differences_keep_one_waveform_clock(self):
        lyric = self.text_file("song.lrc", "[00:00.100]Hello")
        lead = self.tone("lead.wav", 2000, (100, 1500))
        for duration in (1950, 2050):
            with self.subTest(duration=duration):
                mix = self.tone("mix.wav", duration, (0, duration))
                data = calibrate.analyze(mix, lead, lyric)
                self.assertEqual(data["duration"], duration)
                self.assertEqual(len(data["mouth"]), (duration * 24 + 999) // 1000)
                self.assertEqual(len(data["mixWave"]), len(data["leadWave"]))

    def test_lrc_headers_are_not_taken_from_a_guide(self):
        source = self.text_file("source.lrc", "[ar:甲]\n[tonks-ai:1]\n[by:editor]\n[00:01.0]Word")
        self.assertEqual(clocks.metadata(source), ["[ar:甲]", "[tonks-ai:1]"])

    def test_export_rejects_overlapping_edits(self):
        data = dict(
            rows=[cue(0, 900, "A"), cue(800, 1000, "B")],
            duration=1000,
            extra=[],
            mouth=[255] * energy.FPS,
        )
        with self.assertRaises(ValueError):
            calibrate.save_tracks(data, self.root)

    def test_mask_uses_half_open_intervals_at_fractional_frame_boundaries(self):
        data = dict(rows=[cue(101, 501, "word")], duration=1000, extra=[], mouth=[123] * 24)
        calibrate.save_tracks(data, self.root)
        # Frames at 125 through 500 ms are inside the cue.
        self.assertEqual(
            (self.root / "preview.bin").read_bytes(), bytes(3) + bytes([123]) * 10 + bytes(11)
        )

    def test_stereo_lead_to_editable_cues_and_backend_round_trip(self):
        # Opposed channels would disappear if mixed before measuring power.
        lead = self.tone("lead.wav", 6000, (500, 1700), (2500, 3300), (4000, 5500), stereo=True)
        mix = self.tone("mix.wav", 6000, (0, 6000))
        source = self.text_file(
            "source.lrc",
            (
                "[00:00.4]Sun\n[00:00.4]太阳\n[00:01.1]rises\n[00:01.1]升起\n"
                "[00:04.2]Good morning\n[00:04.2]早安\n"
            ),
        )
        guide = self.text_file("guide.lrc", "[00:00.5]Sun rises\n[00:02.2]\n[00:04.0]Good morning")
        data = calibrate.analyze(mix, lead, source, guide)
        self.assertEqual(data["aligned"], 0)
        first, second = data["rows"]
        self.assertAlmostEqual(first["end"], 1700, delta=80)
        self.assertAlmostEqual(second["end"], 5500, delta=80)
        expected = [
            cue(500, first["end"], "Sun rises", "太阳升起"),
            cue(4000, second["end"], "Good morning", "早安"),
        ]
        self.assertEqual(len(data["mouth"]), 6 * energy.FPS)
        self.assertEqual(data["mouth"][2 * energy.FPS], 0)
        self.assertGreater(data["mouth"][3 * energy.FPS], 0)
        calibrate.save_tracks(data, self.root)
        track = self.root / "preview.bin"
        masked = track.read_bytes()
        self.assertEqual(len(masked), len(data["mouth"]))
        self.assertGreater(masked[energy.FPS], 0)
        self.assertGreater(masked[5 * energy.FPS], 0)
        self.assertFalse(any(masked[2 * energy.FPS : 4 * energy.FPS]))
        for filename in ("preview.srt", "preview.lrc"):
            with self.subTest(filename=filename):
                path = self.root / filename
                normalized = self.root / "backend.lrc"
                normalized.write_bytes(normalize_lyrics(path.name, path.read_bytes()))
                self.assertEqual(clocks.read(normalized, data["duration"]), expected)
        (extra,) = data["extra"]
        extra["enabled"] = True
        calibrate.save_tracks(data, self.root)
        self.assertGreater(track.read_bytes()[3 * energy.FPS], 0)


if __name__ == "__main__":
    unittest.main()
