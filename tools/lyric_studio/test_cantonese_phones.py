"""Exercise Jyutping parsing and model projection without downloading weights."""
from pathlib import Path
import sys
import unittest
from unittest.mock import Mock, patch

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import cantonese_phones as yue
import phonetics as ph


class CantoneseTests(unittest.TestCase):
    def test_collapsed_pair_in_a_sustained_phrase_uses_fallback(self):
        def syllable(ms):
            return dict(start=0, end=ms, phones=[[0, ms, "aa", "open", .8]])
        self.assertFalse(ph.reliable([syllable(ms) for ms in [900, 90, 90, 1200]], "yue", .7, 1))
        self.assertTrue(ph.reliable([syllable(ms) for ms in [220, 90, 90, 320]], "yue", .7, 1))

    def test_held_vowel_keeps_the_note_and_emphasis_after_an_onset(self):
        for onset in ("w", "gw", "kw", "j"):
            words = [{"accent": True, "phones": [
                [0, 1800, onset, yue.shape(onset), .3], [1800, 1860, "aan", "open", .3],
            ]}]
            self.assertFalse(yue.nucleus(onset))
            self.assertTrue(yue.nucleus("aan"))
            yue.limit_glides(words)
            self.assertEqual(ph.mouth_cues(words, "yue"), [
                [0, 110, yue.shape(onset)], [110, 1680, "open"], [1680, 1860, "soft"],
            ])
            self.assertEqual(ph.emphasis_spans(words, "yue"), [[110, 450]])

    def test_contextual_reading_preserves_chars_and_syllabic_nasals(self):
        dictionary = Mock()
        dictionary.get_jyutping_list.return_value = [
            ("我", "ngo5"), ("唔", "m4"), ("係", "hai6"), ("，", None),
            ("單", "daan1"), ("車", "ce1"), ("嗯", "ng6"), ("瓩", "cin1 ngaa5"),
        ]
        self.addCleanup(yue.reading.cache_clear)
        with patch.dict(sys.modules, {"ToJyutping": dictionary}):
            text = "我唔係，單車嗯瓩"
            lang, words = ph.pronunciation(text, {}, cantonese=True)
            self.assertEqual(lang, "yue")
            self.assertEqual(words, [
                ("我", ["ng", "o"]), ("唔", ["m"]), ("係", ["h", "ai"]),
                ("單", ["d", "aan"]), ("車", ["c", "e"]), ("嗯", ["ng="]),
                ("瓩", ["c", "in", "ng", "aa"]),
            ])
            dictionary.get_jyutping_list.assert_called_once_with(text.replace("，", ","))
            dictionary.get_jyutping_list.return_value = [("我", "ngo5"), ("字", None)]
            self.assertEqual(yue.reading("我字"), [])
        self.assertEqual(yue.phones("hm1"), ["h", "m"])
        self.assertEqual(yue.phones("hng6"), ["h", "ng="])
        self.assertEqual(yue.phones("bad99"), [])
        self.assertEqual(yue.phones(""), [])

    def test_lip_seal_is_separate_from_vowel_and_not_used_for_coronal_or_velar_stops(self):
        for token, segments in [
            ("sam1", ["s", "a", "m"]), ("gap1", ["g", "a", "p"]),
            ("gwong2", ["gw", "ong"]), ("kwan4", ["kw", "an"]),
            ("jyut6", ["j", "yu", "t"]), ("zoek3", ["z", "oe", "k"]),
        ]:
            self.assertEqual(yue.phones(token), segments)
        for p in ("m", "b", "p"):
            self.assertEqual(ph.shape(p, "yue"), "closed")
        for p in ("ng", "n", "t", "k"):
            self.assertEqual(ph.shape(p, "yue"), "neutral")
        words = [{"phones": [[0, 190, "a", "soft", .7], [190, 230, "p", "closed", .6]]}]
        self.assertEqual(ph.mouth_cues(words, "yue"), [[0, 190, "soft"], [190, 230, "closed"]])

    def test_held_vowels_and_rounding(self):
        for p, start, end in [
            ("aai", "open", "wide"), ("aau", "open", "round"),
            ("oi", "oval", "wide"), ("ui", "round", "wide"),
            ("eoi", "oval", "round"), ("iu", "wide", "round"),
        ]:
            row = [{"phones": [[50, 2050, p, ph.shape(p, "yue"), .8]]}]
            self.assertEqual(ph.mouth_cues(row, "yue"), [[50, 1870, start], [1870, 2050, end]])
            row[0]["phones"][0][1] = 240
            self.assertEqual(ph.mouth_cues(row, "yue"), [[50, 240, start]])
        for p in ("gw", "kw", "w", "yu", "u"):
            self.assertEqual(ph.shape(p, "yue"), "round")
        self.assertEqual(ph.shape("oeng", "yue"), "oval")

    def test_projection_preserves_frame_mass_and_does_not_invent_silence(self):
        observed = []

        def classify(audio, root, lang):
            observed.append(lang)
            names = ["[SIL]", "a", "v", "[UNK]"] if lang == "zh" else ["[SIL]", "P", "NG", "[UNK]"]
            return dict(zip(names, range(4))), np.eye(4, dtype=np.float32)

        with patch.object(ph, "classify", classify):
            ids, probs = yue.classify(np.zeros(640), Path("."))
        self.assertEqual(observed, ["zh", "en"])
        self.assertEqual(probs.shape, (4, len(ids)))
        self.assertTrue(np.isfinite(probs).all())
        np.testing.assert_allclose(probs.sum(axis=1), 1.)
        np.testing.assert_allclose(probs[:, ids[ph.SIL]], [1, 0, 0, 0])
        self.assertGreater(probs[1, ids["p"]], .08)
        self.assertGreater(probs[2, ids["yu"]], .08)
        self.assertEqual(probs[3, ids["[UNK]"]], 1.)
        supported = set(" ".join([*yue._ZH.values(), *yue._EN.values()]).split())
        self.assertEqual(supported, set(ids) - {"[UNK]", ph.SIL})


if __name__ == "__main__":
    unittest.main()
