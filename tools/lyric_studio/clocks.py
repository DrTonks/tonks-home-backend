"""Read real subtitle intervals and optionally transfer a better clock by text."""

from difflib import SequenceMatcher
from pathlib import Path
import re
import sys
import unicodedata

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from sleepy_app.media.lyrics import decode_lyrics, normalize_lyrics, parse_srt_cues

TIME = re.compile(r"\[(\d{1,4}):([0-5]?\d)(?:[.:](\d{1,3}))?\]")


def metadata(path):
    if path.suffix.lower() != ".lrc":
        return []
    allowed = re.compile(r"\[(?:(?:ar|ti|al):[^\[\]\r\n]+|tonks-ai:[01]|language:yue)\]", re.I)
    return [
        line.strip()
        for line in decode_lyrics(path.read_bytes()).splitlines()
        if allowed.fullmatch(line.strip())
    ]


def read(path, duration):
    raw = path.read_bytes()
    if path.suffix.lower() == ".srt":
        cues = parse_srt_cues(decode_lyrics(raw))
        slots = {a: (b, list(lines)) for a, (b, lines) in cues.items()}
    else:
        text = normalize_lyrics(path.name, raw).decode()
        if "[tonks-duet-" in text or re.search(r"(?i)\[offset:\s*[+-]?0*[1-9]", text):
            raise ValueError("先导出单独声部并把 offset 烘焙进时间戳，避免覆盖分轨或偏移")
        entries = []
        for line in text.splitlines():
            value = TIME.sub("", line).strip()
            for m, s, frac in TIME.findall(line):
                start = (int(m) * 60 + int(s)) * 1000 + int(frac.ljust(3, "0"))
                entries.append((start, value))

        # Match the player's parseLRC. Ordinary bilingual entries can drift
        # slightly. Measure from the group start, never across a rest.
        exact = text.startswith("[tonks-srt:1]\n")
        slots = {}
        anchor = None
        for start, value in sorted(entries, key=lambda entry: entry[0]):
            if not exact and value and anchor is not None and start - anchor < 50 and slots[anchor][1]:
                start = anchor
            texts = slots.setdefault(start, (duration, []))[1]
            if value and value not in texts:
                texts.append(value)
            anchor = start
    starts = sorted(slots)
    rows = []
    for i, a in enumerate(starts):
        b, lines = slots[a]
        if not lines:
            continue
        stop = starts[i + 1] if i + 1 < len(starts) else duration
        if a >= duration or min(duration, b, stop) <= a:
            raise ValueError(f"{path.name} 第 {i+1} 行超出了音频时长，请核对录音版本")
        if b > stop and path.suffix.lower() == ".srt" and i + 1 < len(starts):
            raise ValueError("重叠歌词请先按角色拆分，不能混用一条主唱时间线")
        rows.append(dict(start=a, end=min(b, stop, duration), lines=lines))
    if not rows:
        raise ValueError("没有可处理的歌词")
    return rows


def key(text):
    txt = unicodedata.normalize("NFKC", text).casefold().replace("neighbour", "neighbor")
    return "".join(ch for ch in txt if ch.isalnum())


def transfer(source, guide):
    """Align monotonic groups. Never silently drop or reorder translations."""
    n, k = len(source), len(guide)
    if not k <= n <= k * 4:
        raise ValueError("参考轴与歌词分组不匹配，请检查版本或直接使用单份字幕")
    costs = {0: 0.0}
    prev = []
    for j, target in enumerate(guide):
        nxt, parents = {}, {}
        goal = key(target["lines"][0])
        for i, cost in costs.items():
            joined = ""
            for stop in range(i + 1, min(i + 4, n) + 1):
                joined += key(source[stop - 1]["lines"][0])
                if not k - j - 1 <= n - stop <= 4 * (k - j - 1):
                    continue
                score = (
                    1.0
                    if joined == goal
                    else SequenceMatcher(None, joined, goal, autojunk=False).ratio()
                )
                if score < 0.60:
                    continue
                if cost + 1 - score < nxt.get(stop, float("inf")):
                    nxt[stop], parents[stop] = cost + 1 - score, (i, score)
        costs = nxt
        prev.append(parents)
        if not costs:
            raise ValueError(f"参考轴第 {j+1} 行文字不匹配，拒绝套用时间，请单独处理")
    rows = []
    at = n
    for target, parents in reversed(list(zip(guide, prev))):
        i, score = parents[at]
        group = source[i:at]
        cols = max(len(row["lines"]) for row in group)
        lines = []
        for c in range(cols):
            parts = [row["lines"][c] for row in group if c < len(row["lines"])]
            sep = " " if any(re.search("[a-zA-Z]", part) for part in parts) else ""
            lines.append(sep.join(parts))
        rows.append(
            dict(
                target,
                lines=lines,
                sourceStart=group[0]["start"],
                sourceEnd=group[-1]["end"],
                match=round(score, 3),
            )
        )
        at = i
    return rows[::-1]
