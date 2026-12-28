"""Small synthetic tests for the offline model adapter and event clock."""
from pathlib import Path
import sys
import unittest

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import phonetics as ph


class PhoneticsTests(unittest.TestCase):
    @staticmethod
    def ending(tail="OW", gap=42, evidence=.13):
        # A held vowel after an -ing ending, then a pause and a separate note.
        words = [("thinking", ["TH", "IH", "NG", "K", "IH", "NG"]),
                 ("bad", ["B", "AE", "D"])]
        names = [ph.SIL, "TH", "IH", "NG", "K", "B", "AE", "D", "EH", "OW", "N"]
        ids = {p: i for i, p in enumerate(names)}
        level = np.ones(265 + gap)
        scores = np.zeros((len(level), len(ids)))
        for a, b, p in [(0, 12, "TH"), (12, 30, "IH"), (30, 40, "NG"),
                        (40, 49, "K"), (49, 60, "IH"), (60, 68, "N")]:
            scores[a:b, ids[p]] = 1
        level[63:70] = .1
        scores[68:200, ids[ph.SIL]] = .80
        scores[68:200, ids["EH"]] = .16
        scores[68:75, ids["AE"]] = evidence
        scores[68:75, ids[ph.SIL]] -= evidence
        scores[200:200+gap, ids[ph.SIL]] = 1
        level[200:200+gap] = 0
        scores[200+gap:, ids[tail]] = 1
        return scores, ids, words, "en", level, 1., level

    def test_recovers_a_held_final_vowel_before_a_detached_note(self):
        args = self.ending()
        self.assertGreaterEqual(list(ph.path(*args))[-2][2], 200)
        spans = ph.align_line(*args)
        seal, vowel = spans[-3:-1]
        self.assertEqual((seal[1], vowel[1]), ("B", "AE"))
        self.assertLessEqual(seal[2], 65)
        self.assertGreaterEqual(seal[3] - seal[2], 5)
        self.assertEqual(seal[3], vowel[2])
        self.assertLessEqual(vowel[2], 72)
        self.assertGreaterEqual(vowel[3], 190)
        self.assertLessEqual(spans[-1][3], 200)

    def test_preserves_a_supported_ending_short_gaps_and_ambiguous_vowels(self):
        for case in (dict(tail="AE"), dict(gap=18), dict(evidence=.01)):
            with self.subTest(**case):
                args = self.ending(**case)
                self.assertEqual(ph.align_line(*args), list(ph.path(*args)))

    def test_weak_bilabial_cannot_interrupt_an_unbroken_note(self):
        args = self.ending()
        level = args[4]
        level[63:70] = 1
        self.assertEqual(ph.align_line(*args), list(ph.path(*args)))

    def test_speech_silence_does_not_truncate_a_sustained_sung_vowel(self):
        ids = {ph.SIL: 0, "M": 1, "UW": 2, "N": 3}
        scores = np.zeros((230, 4))
        scores[:15, 1] = 1
        scores[15:25, 2] = 1
        scores[25:210, 0] = .95
        scores[210:220, 3] = 1
        scores[220:, 0] = 1
        level = np.r_[np.ones(220), np.zeros(10)]
        spans = list(ph.path(scores, ids, [("moon", ["M", "UW", "N"])], "en", level, 1., level))
        self.assertEqual([p[1] for p in spans], ["M", "UW", "N"])
        self.assertGreaterEqual(spans[1][3], 205)
        self.assertLessEqual(spans[-1][3], 220)

    def test_inhale_requires_a_gap_and_future_singing(self):
        f = np.zeros((4, 160))
        f[0, 40:56] = .09
        f[1, 40:56] = .4
        mask = np.zeros(160, dtype=bool)
        self.assertFalse(ph.breaths(f, mask, 1.))
        mask[90:] = True
        self.assertEqual(ph.breaths(f, mask, 1.), [[400, 560]])
        mask[40:56] = True
        self.assertFalse(ph.breaths(f, mask, 1.))
        mask[40:56] = False
        f[2, 40:56] = .85
        self.assertFalse(ph.breaths(f, mask, 1.))

    def test_emphasis_uses_local_prominence(self):
        words = [dict(start=i*300, end=(i+1)*300) for i in range(3)]
        features = np.ones((4, 90))
        features[0, :30] = features[0, 60:] = .25
        features[3, :] = 240
        ph.accents(words, features, 1.)
        self.assertEqual([w["accent"] for w in words], [False, True, False])

    def test_unavailable_languages_are_not_relabelled(self):
        for line in ("静かな夜", "我 love 你", "a спасибо", "123"):
            self.assertEqual(ph.pronunciation(line, {}), (None, []))
        self.assertEqual(ph.pronunciation("I’m", {"i'm": ["AY", "M"]}),
                         ("en", [("i'm", ["AY", "M"])]))
        self.assertEqual(ph.shape("M", "en"), "closed")
        self.assertEqual(ph.shape("UW", "en"), "round")
        self.assertEqual(ph.shape("uan", "zh"), "oval")

    def test_suspicious_alignment_cannot_drive_a_precise_take(self):
        def word(ms, phone="L", form="neutral"):
            return {"start": 0, "end": ms, "phones": [[0, ms, phone, form, .8]]}
        self.assertFalse(ph.reliable([word(1000)], "en", .8, .8))
        self.assertTrue(ph.reliable([word(2000, "UW", "round")], "en", .7, .8))
        self.assertFalse(ph.reliable([word(80), word(500), word(250)], "zh", .5, .8))
        self.assertFalse(ph.reliable([word(300)], "en", .8, .02))

    def test_emphasis_starts_on_the_vowel_after_a_glide(self):
        words = [{"accent": True, "phones": [
            [0, 120, "W", "round", .8], [120, 2500, "AH", "open", .7],
        ]}]
        self.assertEqual(ph.emphasis_spans(words), [[120, 460]])
