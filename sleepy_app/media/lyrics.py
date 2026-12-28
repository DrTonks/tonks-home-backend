"""Normalize uploaded SRT and LRC lyrics for the existing UTF-8 LRC endpoint."""
import codecs
from html import unescape
from pathlib import Path
import re

MAX_LYRICS_BYTES = 2 * 1024 * 1024

# Require the whole label and a separator. Words like "By" or "作曲" also occur in lyrics.
_CREDIT = re.compile(
    r"^(?:作[词詞曲]|填[词詞]|[词詞]曲?|曲|[编編]曲|[制製]作人|"
    r"混音|母带|母帶|录音|錄音|和声编写|和聲編寫|吉他|贝斯|貝斯|监制|監製|出品人|"
    r"作詞者|作曲者|編曲者|翻译|翻譯|译者|譯者|字幕|歌[词詞]制作|"
    r"by|lyrics(?:\s+by)?|music\s+by|written\s+by|composer|composed\s+by|"
    r"arranger|arranged\s+by|producer|produced\s+by)\s*[:：]",
    re.IGNORECASE,
)
_LRC_TIME = re.compile(r"\[[0-9]{1,4}:[0-5]?[0-9](?:[.:][0-9]{1,3})?\]")
_SRT_TIME = r"([0-9]{1,2}):([0-5][0-9]):([0-5][0-9])[,.]([0-9]{1,3})"
_SRT_RANGE = re.compile(rf"{_SRT_TIME}\s*-->\s*{_SRT_TIME}")
_STYLE = re.compile(r"\{\\[^{}]*\}|</?(?:[ibus]|font)\b[^<>]*>", re.IGNORECASE)
_BREAK = re.compile(r"\n|<br\s*/?>|\\N", re.IGNORECASE)


def _is_credit(text: str) -> bool:
    if text.startswith("[") and text.endswith("]"):
        text = text[1:-1].strip()
    return bool(_CREDIT.match(text))


def _filter_lrc(source: str) -> str:
    # Keep the original time tags, empty rests, and the opaque first-line duet score.
    output = []
    has_lyrics = False
    for line in source.split("\n"):
        if line.strip().startswith("[tonks-voice-v1:"):
            continue  # Generated for a different recording. Never inherit on upload.
        text, count = _LRC_TIME.subn("", line)
        text = text.strip()
        if re.match(r"\[[0-9]+:", text):
            raise ValueError("invalid LRC timestamp")
        if _is_credit(text):
            continue
        if count and text:
            has_lyrics = True
        output.append(line)
    if not has_lyrics:
        raise ValueError("no timed lyrics found in LRC")
    return "\n".join(output)


def _milliseconds(hours: str, minutes: str, seconds: str, fraction: str) -> int:
    return ((int(hours) * 60 + int(minutes)) * 60 + int(seconds)) * 1000 + int(fraction.ljust(3, "0"))


def _tag(milliseconds: int) -> str:
    minutes, rest = divmod(milliseconds, 60_000)
    seconds, fraction = divmod(rest, 1000)
    return f"[{minutes:02d}:{seconds:02d}.{fraction:03d}]"


def parse_srt_cues(source: str) -> dict[int, tuple[int, dict[str, None]]]:
    """Group bilingual cues before applying any player-specific hold limits."""
    # Translation tracks may be separate blocks or lines inside a single block.
    cues: dict[int, tuple[int, dict[str, None]]] = {}
    for number, block in enumerate(re.split(r"\n[ \t]*\n", source.strip()), 1):
        if not block.strip():
            continue
        lines = block.strip().split("\n")
        if lines[0].strip().isdigit():
            lines.pop(0)
        match = _SRT_RANGE.fullmatch(lines[0].strip()) if lines else None
        if not match or any(_SRT_RANGE.fullmatch(line.strip()) for line in lines[1:]):
            raise ValueError(f"invalid SRT timing in block {number}")
        start = _milliseconds(*match.groups()[:4])
        end = _milliseconds(*match.groups()[4:])
        if end <= start:
            raise ValueError(f"invalid SRT interval in block {number}")

        body = _STYLE.sub("", "\n".join(lines[1:]))
        for line in _BREAK.split(body):
            text = unescape(line).strip()
            if "\n" in text or "\r" in text or _LRC_TIME.search(text):
                raise ValueError("unexpected embedded timestamp or newline in SRT")
            if not text or _is_credit(text):
                continue
            previous_end, texts = cues.get(start, (end, {}))
            texts[text] = None
            cues[start] = max(previous_end, end), texts

    if not cues:
        raise ValueError("no timed lyrics found in SRT")
    return cues


def _convert_srt(source: str) -> str:
    cues = parse_srt_cues(source)
    output = ["[tonks-srt:1]"]
    starts = sorted(cues)
    # Some LRC-to-SRT exporters fill every gap until the next line or song end.
    # Only in that fully continuous format, use the player's normal 7 s hold
    # for unusually long lines. Respect timestamps from manually spaced scores.
    # Two or three contiguous lines can easily be genuine sustained notes.
    continuous = len(starts) >= 8 and all(cues[a][0] == b for a, b in zip(starts, starts[1:]))
    for index, start in enumerate(starts):
        end, texts = cues[start]
        if continuous and end - start > 12_000:
            end = start + 7_000
        output.extend(_tag(start) + text for text in texts)
        # An adjacent or overlapping cue already marks the end of this interval.
        if index + 1 == len(starts) or end < starts[index + 1]:
            output.append(_tag(end))
    return "\n".join(output)


def decode_lyrics(raw: bytes) -> str:
    if len(raw) > MAX_LYRICS_BYTES:
        raise ValueError("lyrics exceed the 2 MB limit")
    encoding = "utf-16" if raw.startswith((codecs.BOM_UTF16_LE, codecs.BOM_UTF16_BE)) else "utf-8-sig"
    try:
        source = raw.decode(encoding)
    except UnicodeDecodeError as err:
        raise ValueError("lyrics must be UTF-8 or UTF-16 with a BOM") from err
    if "\x00" in source:
        raise ValueError("invalid binary lyrics")
    return source.replace("\r\n", "\n").replace("\r", "\n")


def normalize_lyrics(filename: str, raw: bytes) -> bytes:
    """Return UTF-8 LRC bytes, or raise ValueError before the upload is saved."""
    extension = Path(filename).suffix.lower()
    if extension not in (".srt", ".lrc"):
        raise ValueError("lyrics must be an .lrc or .srt file")
    source = decode_lyrics(raw)
    result = _convert_srt(source) if extension == ".srt" else _filter_lrc(source)
    return result.encode("utf-8")
