"""Suggest phrase boundaries. Quiet regions outrank attention on long rests."""

import numpy as np
from scipy.ndimage import gaussian_filter1d
from scipy.signal import butter, sosfilt
import soundfile as sf

STEP = 10
FPS = 24


def levels(path, duration=None):
    x, rate = sf.read(path, dtype="float32", always_2d=True)
    if len(x) < rate // 10 or not np.isfinite(x).all() or rate < 8000:
        raise ValueError("无效音频")
    # VBR MP3 headers can report an estimated duration. The decoded samples
    # are authoritative, including when choosing the final mouth frame.
    if duration is None:
        duration = round(len(x) * 1000 / rate)
    elif abs(len(x) * 1000 / rate - duration) > 100:
        raise ValueError("主唱与成品时长差超过 100 ms，请用同一版且保留前后留白")
    # Mean power across channels avoids cancelling an out-of-phase vocal.
    y = sosfilt(
        butter(2, [95, min(6000, 0.45 * rate)], btype="bandpass", fs=rate, output="sos"), x, axis=0
    )
    power = np.mean(y * y, axis=1)
    samples = round(duration * rate / 1000)
    if samples > len(power):
        power = np.pad(power, (0, samples - len(power)))
    else:
        power = power[:samples]
    indices = np.arange(0, duration, STEP, dtype=np.int64) * rate // 1000
    rms = np.sqrt(np.add.reduceat(power, indices) / np.diff(np.r_[indices, len(power)]))
    return gaussian_filter1d(rms, 1.4), len(x), rate


def islands(rms):
    high = np.percentile(rms, 95)
    low = np.percentile(rms, 10)
    gate = max(high * 0.037, min(high * 0.18, low * 3), 1e-5)
    edges = np.diff(np.r_[0, rms > gate, 0])
    runs = []
    for a, b in zip(np.where(edges == 1)[0], np.where(edges == -1)[0]):
        if b - a < 4:
            continue
        a, b = int(a) * STEP, int(b) * STEP
        if runs and a - runs[-1][1] < 170:
            runs[-1][1] = b
        else:
            runs.append([a, b])
    return [(a, b) for a, b in runs if b - a >= 100]


def propose(rows, runs, hints, rms):
    """Use timestamps as the anchor; never fill an explicit rest."""
    result = []
    for i, row in enumerate(rows):
        a, b = row["start"], row["end"]
        flags = []
        hint = hints[i]
        if row.get("match", 1) < 0.94:
            flags.append("分句有出入")
        if abs(a - row.get("sourceStart", a)) >= 1200 and (
            not i
            or abs(
                a
                - row.get("sourceStart", a)
                - (rows[i - 1]["start"] - rows[i - 1].get("sourceStart", rows[i - 1]["start"]))
            )
            >= 1000
        ):
            flags.append("参考轴有跳变")
        if hint and abs(hint[0] - a) > 740:
            flags.append("核对起声")
        if hints[i] is None and any(hints):
            flags.append("缺少对齐依据")

        # An onset after an extended quiet gap can start slightly before its
        # caption. Move the in-point only if we can preserve explicit pauses.
        left = rows[i - 1]["end"] if i else 0
        lo = max(result[-1]["start"] + 100 if i else 0, (left if left < a else 0))
        start = a
        for j, (x, y) in enumerate(runs):
            silence = x - (runs[j - 1][1] if j else 0)
            if (not i or left == a) and silence >= 480 and -550 <= x - a < -100 and y > a + 100:
                start = max(lo, x - 30)
                break
        if start < a and result:
            result[-1]["end"] = min(result[-1]["end"], start)

        active = [(max(x, start), min(y, b)) for x, y in runs if min(y, b) - max(x, start) >= 90]
        end = b
        if not active:
            flags.append("未检出主唱")
        else:
            if active[0][0] > start + 780:
                flags.append("开头有长停顿")
            # Stop before an extra vocal when the text also aligns before
            # that vocal. Without evidence, leave the line intact for review.
            last = active[-1][1]
            for j in range(1, len(active)):
                prev, nxt = active[j - 1][1], active[j][0]
                gap = nxt - prev
                if gap < 360 or prev - start < 400:
                    continue
                after_text = hint and prev - 700 <= hint[1] <= nxt + 750
                # A short final syllable may belong to this line. It is a
                # likely early entrance only if it continues across the cue.
                short_tail = b - nxt <= 650
                next_syllable = short_tail and any(x == nxt and y > b + 100 for x, y in runs)
                if short_tail and not next_syllable and gap <= 3500:
                    flags.append("核对尾字")
                    continue
                if next_syllable or (after_text and b - start > 4500) or gap > 3500:
                    last = prev
                    flags.append("核对交接" if next_syllable else "句后仍有人声")
                    break
                if gap > 900:
                    flags.append("句中长停顿")
            if b - last >= 360 and last - start >= 200:
                end = last
            # A deep valley followed by a new attack can be an early entrance
            # or a quiet consonant. Let the listener decide, don't erase it.
            valley = False
            if b - start > 4000 and end == b:
                tail = rms[(b - 850) // STEP : b // STEP]
                valley = (
                    np.max(tail[-12:]) > 0.25 * np.max(tail)
                    and np.count_nonzero(tail < np.max(tail) * 0.18) >= 26
                )
            if end - start > 10000 or (hint and abs(hint[1] - end) > 1050 and end == b) or valley:
                flags.append("核对长音")
        result.append(
            dict(
                row,
                start=start,
                end=end,
                baseStart=a,
                baseEnd=b,
                hint=hint,
                flags=list(dict.fromkeys(flags)),
            )
        )
    return result


def extras(rows, runs, duration):
    """Detached phrases can be breaths, background leakage or wordless lead."""
    intervals = []
    for i, row in enumerate(rows):
        left = row["end"]
        right = rows[i + 1]["start"] if i + 1 < len(rows) else duration
        for a, b in runs:
            x, y = max(a, left), min(b, right)
            if y - x >= 450 and b <= right:
                intervals.append(dict(after=i, start=x, end=y, enabled=False))
    return intervals


def envelope(rms, frames):
    # Keep one common reference level so that clips remain comparable while
    # dragging boundaries. Mask this raw track on export, not before editing.
    idx = np.minimum(len(rms) - 1, np.rint(np.arange(frames) * 1000 / (FPS * STEP)).astype(int))
    values = gaussian_filter1d(rms[idx], 0.55)
    values /= max(1e-5, np.percentile(values, 95))
    return np.rint(np.clip((values - 0.025) / 0.975, 0, 1) ** 0.62 * 255).astype("u1").tolist()


def wave(rms):
    return (
        np.rint(255 * np.minimum(1, rms / max(np.percentile(rms, 99.8), 1e-5)) ** 0.65)
        .astype("u1")
        .tolist()
    )
