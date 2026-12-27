"""Upload compatibility for ordinary, duet, and bilingual lyrics."""
import codecs
import unittest

from sleepy_app.media.lyrics import MAX_LYRICS_BYTES, normalize_lyrics


class NormalizeLyricsTests(unittest.TestCase):
    def test_bilingual_srt_groups_equal_starts_and_marks_gaps(self):
        source = """1
00:00:00,000 --> 00:00:01,000
 作曲 : Composer

2
00:00:00,000 --> 00:00:01,000
[by:Editor]

3
00:00:12,955 --> 00:00:19,312
{\\an8}<font color="#fff"><i>One &amp; two</i></font>

4
00:00:12,955 --> 00:00:19,312
第一句

5
00:00:19,312 --> 00:00:25,633
<b>Next</b>
第二句

6
00:00:27,000 --> 00:00:57,999
End<br/>最后一句"""
        expected = """[tonks-srt:1]
[00:12.955]One & two
[00:12.955]第一句
[00:19.312]Next
[00:19.312]第二句
[00:25.633]
[00:27.000]End
[00:27.000]最后一句
[00:57.999]"""
        for ending, encoding in [("\r\n", "utf-8-sig"), ("\r", "utf-16"), ("\n", "utf-8")]:
            with self.subTest(encoding=encoding):
                raw = source.replace("\n", ending).encode(encoding)
                converted = normalize_lyrics("song.SRT", raw)
                self.assertEqual(converted.decode(), expected)
                self.assertEqual(normalize_lyrics("song.lrc", converted), converted)

    def test_long_holds_only_capped_for_continuous_exports(self):
        source = """00:02:08,744 --> 00:02:20,744
Exactly 12 s

00:02:20,744 --> 00:03:00,000
Long break

00:02:20,744 --> 00:03:00,000
间奏

00:03:00,000 --> 00:03:12,001
Outro"""
        self.assertIn("[03:12.001]", normalize_lyrics("short.srt", source.encode()).decode())
        prefix = "".join(f"00:02:0{i},744 --> 00:02:0{i+1},744\nnote\n\n" for i in range(3, 8))
        source = prefix + source
        self.assertTrue(normalize_lyrics("song.srt", source.encode()).decode().endswith("""[02:08.744]Exactly 12 s
[02:20.744]Long break
[02:20.744]间奏
[02:27.744]
[03:00.000]Outro
[03:07.000]"""))
        for interval in ["00:02:20,743", "00:02:20,745"]:
            with self.subTest(interval=interval):
                spaced = source.replace("00:02:20,744", interval, 1)
                result = normalize_lyrics("song.srt", spaced.encode()).decode()
                self.assertNotIn("[02:27.744]", result)
                self.assertTrue(result.endswith("[03:12.001]"))
        single = source.split("\n\n")[-1]
        self.assertTrue(normalize_lyrics("single.srt", single.encode()).endswith(b"[03:12.001]"))

    def test_unordered_overlapping_cues_and_fractional_seconds(self):
        source = """02:00:00.05 --> 02:00:02.5
Next

01:59:58,910 --> 02:00:01,001
Before

01:59:58,910 --> 02:00:01,001
Before"""
        raw = codecs.BOM_UTF16_BE + source.encode("utf-16-be")
        self.assertEqual(normalize_lyrics("song.srt", raw).decode(),
                         "[tonks-srt:1]\n[119:58.910]Before\n[120:00.050]Next\n[120:02.500]")

    def test_only_explicit_credit_labels_are_filtered(self):
        credits = ["作词：甲", " 作曲 : 乙", "编曲:丙", "制作人 ：丁", "[by:Editor]", "Lyrics by: A"]
        lyrics = ["作词的人", "作曲时的心情", "By my side", "You --> Me", "唱：我们的歌", "I <3 you"]
        lrc = "\n".join("[00:01][00:09.00]" + line for line in credits + lyrics)
        srt = "00:00:01,000 --> 00:00:02,000\n" + "\n".join(credits + lyrics)
        self.assertEqual(normalize_lyrics("x.lrc", lrc.encode()).decode().splitlines(),
                         ["[00:01][00:09.00]" + line for line in lyrics])
        self.assertEqual(normalize_lyrics("x.srt", srt.encode()).decode().splitlines()[1:-1],
                         ["[00:01.000]" + line for line in lyrics])

    def test_duet_metadata_timestamps_and_rests_survive(self):
        header = "[tonks-duet-v1:dGVzdA==]\n[ar:甲,乙]\n[tonks-ai:1]\n[ti:合唱]\n[offset:-300]"
        track = "[0:1.2][01:03:456] 歌词 \n[00:02]\n[02:00.000]尾声"
        source = header + "\n[by:editor]\n[00:00]词：甲\n" + track
        self.assertEqual(normalize_lyrics("duet.LRC", source.encode("utf-8-sig")).decode(),
                         header + "\n" + track)

    def test_invalid_srt_times_even_after_a_valid_cue(self):
        valid = "1\n00:00:01,000 --> 00:00:02,000\nFirst\n\n"
        for timing in ["00:00:11,000 --> 00:00:11,000", "00:00:12,000 --> 00:00:11,000",
                       "00:60:00,000 --> 01:00:01,000", "00:00:11,000 --> 00:00:60,000",
                       "00:00:00,000 -> 00:00:02,000", "1"]:
            with self.subTest(timing=timing), self.assertRaises(ValueError):
                normalize_lyrics("song.srt", (valid + timing + "\nSecond").encode())

    def test_invalid_files_and_missing_lyrics(self):
        for filename, raw in [
            ("x.txt", b"[00:00]hello"), ("x.lrc", b"[00:00]\xff"), ("x.lrc", b"[00:00]a\x00"),
            ("x.lrc", b"a" * (MAX_LYRICS_BYTES + 1)), ("x.lrc", b"[00:90]bad"), ("x.lrc", b"[12345:00]bad"),
            ("x.lrc", b"[ar:artist]\n[00:00][by:editor]\n[00:01.000]"),
            ("x.srt", b"00:00:00,000 --> 00:00:01,000\n[02:00]not a cue"),
            ("x.srt", b""), ("x.srt", b"01\n00:00:00,000 --> 00:00:01,000\n<i>[by:editor]</i>"),
        ]:
            with self.subTest(filename=filename, length=len(raw)), self.assertRaises(ValueError):
                normalize_lyrics(filename, raw)
