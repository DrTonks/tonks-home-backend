"""Offline tests. No models, private lyrics or GPU required."""

import importlib.util
from pathlib import Path
import unittest

if __package__:
    from .align_whisper import _dtw, _groups, _has_support, align
else:
    from align_whisper import _dtw, _groups, _has_support, align


class LocalWhisperTests(unittest.TestCase):
    def test_empty_input_does_not_load_whisper(self):
        self.assertEqual(align(Path("unused"), [], Path("missing"), "ja"), [])

    def test_missing_local_model_fails_without_downloading(self):
        rows = [{"start": 0, "end": 50, "text": "one"}]
        with self.assertRaises(FileNotFoundError):
            align(Path("unused"), rows, Path(__file__).with_suffix(".missing"), "en")

    def test_invalid_language(self):
        with self.assertRaises(ValueError):
            align(Path("unused"), [], Path("missing"), "de")

    def test_windows_obey_token_limit_and_split_at_breaks(self):
        lines = [
            (0, 0, 2500, [1, 2]),
            (1, 2500, 5000, [3]),
            (2, 5000, 7000, [4]),
            (3, 8200, 19000, [5]),
            (4, 19000, 22000, [6]),
            (5, 22000, 25000, [7, 8, 9, 10]),
        ]
        self.assertEqual(list(_groups(lines, 3)), [lines[:2], [lines[2]], [lines[3]], [lines[4]]])

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "optional audio dependencies")
    def test_monotone_path_with_sustained_note(self):
        import numpy as np

        scores = np.array([[5, 0, 0, 0, 0], [0, 3, 2, 5, 0], [0, 0, 0, 2, 3]])
        self.assertEqual(_dtw(scores).tolist(), [0, 1, 4, 5])
        self.assertIsNone(_dtw(scores[:, :2]))
        self.assertIsNone(_dtw(np.array([[np.nan]])))

    @unittest.skipUnless(importlib.util.find_spec("numpy"), "optional audio dependencies")
    def test_long_pause_followed_by_a_new_voice_is_not_a_sustained_note(self):
        import numpy as np

        active = np.ones(16_000)
        silence = np.zeros(48_000)
        self.assertTrue(_has_support(active))
        self.assertFalse(_has_support(silence))
        self.assertFalse(_has_support(np.r_[active, silence]))
        self.assertFalse(_has_support(np.r_[active, silence, active]))


if __name__ == "__main__":
    unittest.main()
