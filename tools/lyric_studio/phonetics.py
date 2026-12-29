"""Offline frame alignment. No downloader, network client or model-supplied code."""
from functools import lru_cache
from pathlib import Path
import json
import re
import sys
import unicodedata

import numpy as np
from scipy.ndimage import gaussian_filter1d
from scipy.signal import resample_poly
from scipy.special import softmax
import soundfile as sf

# All internal clocks are 10 ms. Use plain ms in the studio and API.
SIL = "[SIL]"
LATIN = re.compile(r"[a-z]+(?:'[a-z]+)*")
KANA = re.compile(r"[ぁ-ゖァ-ヺ]")
HAN = re.compile(r"[\u3400-\u9fff]")
EXTRA = {"tryna": "T R AY N AH", "gonna": "G AH N AH", "wanna": "W AA N AH",
         "ooh": "UW", "ah": "AA", "oh": "OW", "woah": "W OW", "yeah": "Y AE"}


@lru_cache(maxsize=1)
def dictionary(path):
    lex = {}
    with path.open(encoding="utf-8") as f:
        for line in f:
            key, _, value = line.partition(" ")
            lex.setdefault(key, re.sub(r"[012]", "", value.split("#")[0]).split())
    for word, phones in EXTRA.items():
        lex.setdefault(word, phones.split())
    return lex


def pronunciation(text, lex, *, japanese=False, kanji=False, cantonese=False):
    text = unicodedata.normalize("NFKC", text).lower().replace("’", "'")
    if len(text) > 240 or re.search(r"[가-힣\d]", text):
        return None, []
    if KANA.search(text) or (kanji and HAN.search(text)):
        if not japanese or any(c.isalpha() and not (KANA.fullmatch(c) or HAN.fullmatch(c) or c in "ー々")
                               for c in text):
            return None, []
        from japanese_phones import reading
        return "ja", reading(text)
    if re.search(r"[ぁ-ヿ]", text):
        return None, []
    if any(c.isalpha() and not (HAN.fullmatch(c) or "a" <= c <= "z") for c in text):
        return None, []
    if HAN.search(text) and not LATIN.search(text):
        if cantonese:
            from cantonese_phones import reading
            return "yue", reading(text)
        from pypinyin import Style, lazy_pinyin
        chars = "".join(HAN.findall(text))
        first = lazy_pinyin(chars, style=Style.INITIALS, strict=True)
        last = lazy_pinyin(chars, style=Style.FINALS, strict=True)
        words = []
        for c, a, b in zip(chars, first, last):
            b = {"uei": "ui", "uen": "un", "ü": "v"}.get(b, b.replace("ü", "v"))
            if b == "i" and a in ("zh", "ch", "sh", "r"):
                b = "iii"
            elif b == "i" and a in ("z", "c", "s"):
                b = "ii"
            words.append((c, [a, b] if a else [b]))
        return "zh", words
    if not HAN.search(text):
        words = [(w, lex.get(w, [])) for w in LATIN.findall(text)]
        return "en", words
    return None, []


# (medial, sustained vowel, release). Nasals soften the opening without
# a lip seal. Include the contracted finals used by the Mandarin model.
_FINALS = {
    "ai": (None, "open", "wide"), "ei": (None, "soft", "wide"),
    "ao": (None, "open", "round"), "ou": (None, "oval", "round"),
    "ia": ("wide", "open", None), "ie": ("wide", "soft", None),
    "iao": ("wide", "open", "round"), "iou": ("wide", "oval", "round"),
    "ua": ("round", "open", None), "uo": ("round", "oval", None),
    "uai": ("round", "open", "wide"), "ui": ("round", "soft", "wide"),
    "ve": ("round", "soft", None), "an": (None, "open", "soft"),
    "ian": ("wide", "soft", None), "uan": ("round", "open", "soft"),
    "van": ("round", "soft", None), "iang": ("wide", "open", None),
    "uang": ("round", "open", None), "iong": ("wide", "oval", None),
}


def shape(phone, lang):
    if lang == "yue":
        from cantonese_phones import shape as cantonese_shape
        return cantonese_shape(phone)
    if phone.lower() in ("m", "p", "b"):
        return "closed"
    if lang == "ja":
        if phone == "N":
            return "soft"
        return {"a": "open", "i": "wide", "u": "oval", "e": "soft", "o": "round"}.get(
            phone[-1:], "neutral")
    if lang == "zh":
        if phone in _FINALS:
            return _FINALS[phone][1]
        if phone.startswith(("ua", "uo", "ou", "o")):
            return "oval"
        if phone.startswith(("u", "v", "iong")):
            return "round"
        if "a" in phone:
            return "open"
        if phone.startswith(("i", "ei")):
            return "wide"
        if phone.startswith("e"):
            return "soft"
    else:
        for form, group in (("round", ("UW", "UH", "W")), ("oval", ("AO", "OW", "OY")),
                            ("wide", ("IY",)), ("soft", ("EH", "ER", "IH", "EY")),
                            ("open", ("AA", "AE", "AY", "AW", "AH"))):
            if phone in group:
                return form
    return "neutral"


def classify(audio, root, lang):
    if lang == "yue":
        from cantonese_phones import classify as cantonese_scores
        return cantonese_scores(audio, root)
    if lang == "ja":
        from japanese_phones import classify as japanese_scores
        return japanese_scores(audio, root / "ja.npz")

    import onnxruntime as ort
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = 3
    opts.inter_op_num_threads = 1
    net = ort.InferenceSession(str(root / (lang + ".onnx")), opts, providers=["CPUExecutionProvider"])
    vocab = json.loads((root / (lang + ".json")).read_text(encoding="utf-8"))
    # Pool tone variants. Sung pitch is not a reliable lexical tone cue.
    names = list(dict.fromkeys(re.sub("[1-5]$", "", p) for p in vocab))
    pool = np.zeros((len(vocab), len(names)), dtype=np.float32)
    for p, i in vocab.items():
        pool[i, names.index(re.sub("[1-5]$", "", p))] = 1
    n = len(audio) // 160
    out = np.zeros((n, len(names)), dtype=np.float32)
    for first in range(0, n, 1000):
        last = min(n, first + 1000)
        # Drop context from adjacent chunks. Frame centres are ~20 ms in.
        pad = 80
        left, right = max(0, first - pad), min(n, last + pad)
        x = audio[left * 160:right * 160]
        x = np.pad(x, (320, 320))
        x = (x - x.mean()) / max(x.std(), 1e-5)
        pred = net.run(None, {net.get_inputs()[0].name: x[None].astype("f")})[0][0]
        if abs(len(pred) - len(x) // 160) > 4 or not np.isfinite(pred).all():
            raise ValueError("unexpected acoustic model output")
        i = first - left
        out[first:last] = softmax(pred[i:i + last - first], axis=1) @ pool
    return {name: col for col, name in enumerate(names)}, gaussian_filter1d(out, .85, axis=0)


def features(audio):
    """RMS, high-band fraction, normalized autocorrelation and coarse f0."""
    n = len(audio) // 160
    frames = np.lib.stride_tricks.sliding_window_view(np.pad(audio, (320, 320)), 640)[::160][:n]
    groups = []
    for start in range(0, n, 1024):
        x = frames[start:start + 1024]
        rms = np.sqrt(np.mean(x*x, axis=1))
        spec = abs(np.fft.rfft(x * np.hanning(640), 1024)) ** 2
        high = spec[:, 96:].sum(1) / (spec.sum(1) + 1e-12)
        corr = np.fft.irfft(spec)
        lag = np.argmax(corr[:, 20:181], axis=1) + 20
        periodic = corr[np.arange(len(lag)), lag] / (corr[:, 0] + 1e-12)
        groups.append(np.column_stack((rms, high, periodic, 16000 / lag)))
    return np.concatenate(groups).T


def path(probs, ids, words, lang, rms, ref, periodic, *, hold_onset=False):
    """Monotone Viterbi. Require consonants, let nuclei sustain and skip optional rests."""
    states = [(SIL, -1)]
    for j, (_, phones) in enumerate(words):
        states.extend((p, j) for p in phones)
        states.append((SIL, -1))
    n, count = len(probs), len(states)
    if n < count or n > 3000 or count > 420:
        return
    cols = [ids[p] for p, _ in states]
    silent = np.array([p == SIL for p, _ in states])
    if lang == "yue":
        from cantonese_phones import nucleus
    else:
        def nucleus(p):
            return shape(p, lang) not in ("neutral", "closed")

    vowels = np.array([nucleus(p) for p, _ in states])
    # A small alternative-vowel likelihood reduces stretched consonants on held notes.
    vcols = [v for p, v in ids.items() if nucleus(p)]
    values = probs[:, cols] + .001
    values[:, vowels] += .035 * probs[:, vcols].sum(1, keepdims=True)
    values[:, silent] += np.clip(1 - rms[:, None] / (ref * .048), 0, 1) * .8
    # Speech models often call a sung vowel silence. Trust strong periodic
    # lead energy over silence here, without forcing air/noise into a note.
    voiced = np.clip((periodic - .31) / .35, 0, 1) * np.clip((rms/ref - .025)/.16, 0, 1)
    values[:, silent] *= np.exp(-6 * voiced[:, None])
    sustain = voiced * (probs[:, ids[SIL]] + .15)
    values[:, vowels] += .42 * sustain[:, None]
    cost = np.log(values)
    # Avoid extending a weak consonant into a long voiced note.
    cost[:, ~(silent | vowels)] -= .75 * voiced[:, None]
    cost[:, silent] -= .25
    # Speech models under-detect legato. Give stressed sung vowels space
    # without letting an unstressed article absorb the final held note.
    if lang == "en":
        nuclei = [j for k, (_, j) in enumerate(states) if vowels[k]]
        stride = min(43, n / max(1, len(nuclei)))
        clock = np.arange(n)
        for k, (p, j) in enumerate(states):
            if j < 0:
                continue
            if words[j][0] in ("a", "the", "an", "to") and j < len(words)-1:
                cost[:, k] -= .42 * voiced
            if j == len(words)-1 and vowels[k]:
                cost[:, k] += .17 * sustain
            if len(nuclei) >= 3 and n < 900:
                left = sum(i < j for i in nuclei) * stride
                right = sum(i <= j for i in nuclei) * stride if j < len(words)-1 else n
                offset = np.maximum(left-clock, clock-right)
                cost[:, k] -= .65 * np.clip((offset - 20) / 45, 0, 1)
    # Each phone takes at least 20 ms when the line allows it.
    repeat = np.where(silent | (n < 2*count), 1, 2)
    if n >= 5*count:
        repeat[vowels] = 6
        repeat[~silent & ~vowels] = 3
        # A weak bilabial at a recovered onset needs a visible seal at 24 Hz.
        if hold_onset and words[-1][1][0] in ("B", "M", "P"):
            onset = count - 1 - len(words[-1][1])
            repeat[onset] = 5
        if repeat.sum() > n:
            repeat = np.where(silent, 1, 2)
    state = np.repeat(np.arange(count), repeat)
    cost = cost[:, state]
    skip = np.r_[False, False, silent[state[1:-1]]]
    previous = np.full(len(state), -np.inf)
    previous[0] = 0
    back = np.empty(cost.shape, dtype=np.uint8)
    for i, scores in enumerate(cost):
        choices = np.stack((previous, np.r_[-np.inf, previous[:-1]],
                            np.where(skip, np.r_[-np.inf, -np.inf, previous[:-2]], -np.inf)))
        back[i] = choices.argmax(axis=0)
        previous = choices.max(axis=0) + scores
    at = len(state) - 1 - int(previous[-2] > previous[-1])
    if not np.isfinite(previous[at]):
        return
    labels = np.empty(n, dtype=int)
    for i in reversed(range(n)):
        labels[i] = state[at]
        at -= int(back[i, at])
    bounds = np.r_[0, np.flatnonzero(np.diff(labels)) + 1, n]
    for a, b in zip(bounds, bounds[1:]):
        p, j = states[labels[a]]
        if j >= 0:
            yield j, p, int(a), int(b), float(np.max(probs[a:b, ids[p]]))


def hits(phones):
    return sum(score >= .08 for *_, score in phones)


def align_line(probs, ids, words, lang, rms, ref, periodic):
    """Retry a weak English ending before a pause, keeping the subtitle clock."""
    phones = list(path(probs, ids, words, lang, rms, ref, periodic))
    if lang != "en" or not phones or len(words) < 2:
        return phones
    last = len(words) - 1
    tail = [p for p in phones if p[0] == last]
    if not tail or hits(tail):
        return phones

    # A detached echo or an ad-lib can pull the last word past a rest,
    # stretching the preceding vowel across the actual sung syllable.
    if not any(j == last - 1 and b - a >= 45 and shape(p, lang) not in ("neutral", "closed")
               for j, p, a, b, _ in phones):
        return phones
    onset = tail[0][2]
    quiet = rms < .12 * ref
    gaps = np.flatnonzero(np.diff(np.r_[False, quiet, False])).reshape(-1, 2)
    stop = next((a for a, b in reversed(gaps)
                 if b - a >= 24 and a < onset <= b + 10), None)
    if not stop:
        return phones
    retry = list(path(probs[:stop], ids, words, lang, rms[:stop], ref,
                      periodic[:stop], hold_onset=True))

    if hits(retry) <= hits(phones):
        return phones
    ending = [p for p in retry if p[0] == last]
    _, first, a, b, score = ending[0]
    # Don't force a lip closure into an uninterrupted vowel without
    # evidence of either the consonant or a dip in the lead signal.
    if shape(first, lang) == "closed" and score < .08 and not quiet[a:b].any():
        return phones
    sustained = any(score >= .08 and b - a >= 24 and
                    phone != "W" and shape(phone, lang) not in ("neutral", "closed")
                    for _, phone, a, b, score in ending)
    return retry if sustained else phones


def breaths(acoustic, occupied, ref):
    # Quiet, noisy inhalations in gaps only. Suppress consonants within 60 ms.
    from scipy.ndimage import maximum_filter1d, binary_closing
    rms, high, voiced, _ = acoustic
    near = maximum_filter1d(occupied, size=13)
    mask = ((rms > .012*ref) & (rms < .38*ref) & (high > .095) & (voiced < .42))
    mask = binary_closing(mask, structure=np.ones(5)) & ~near
    changes = np.diff(np.r_[0, mask, 0])
    result = []
    for a, b in zip(*[np.flatnonzero(changes == c) for c in (1, -1)]):
        if (9 <= b-a <= 66 and occupied[b:b+105].any() and
                np.percentile(rms[a:b], 90) > .028*ref and np.mean(high[a:b]) < .94):
            result.append([int(a)*10, int(b)*10])
    return result


def accents(words, acoustic, ref):
    rms, _, voiced, pitch = acoustic
    scores = []
    for word in words:
        a, b = word["start"]//10, word["end"]//10
        freq = pitch[a:b][voiced[a:b] > .52]
        loud = float(np.percentile(rms[a:b], 80)) / ref
        if len(freq) < 4 or loud < .16 or b-a < 8:
            scores.append(0.)
            continue
        # Relative prominence, not lexical stress. Cap pitch and duration bonuses.
        note = np.clip(np.log2(np.median(freq) / 200), -1, 1.3)
        scores.append(loud**.65 * (1 + .14*note) * min(1.2, ((b-a)/30)**.23))
    if not scores:
        return
    threshold = max(.66, np.median(scores)*1.13)
    for i, value in enumerate(scores):
        words[i]["accent"] = bool(value >= threshold and value == max(scores[max(0,i-1):i+2]))


def reliable(words, lang, ratio, peak):
    # A high mean support alone can hide a run of compressed syllables,
    # or a whole sustained vowel assigned to a final consonant.
    if ratio < .36 or peak < .07:
        return False
    # A spread or rounded onset can be mistaken for a held note by the
    # approximate Cantonese classifier. Avoid crowding two syllables into a
    # fraction of one beat in otherwise sustained phrases.
    if lang == "yue" and len(words) >= 3:
        lengths = [w["end"] - w["start"] for w in words]
        if sum(lengths) / len(words) > 350 and any(max(a, b) < 100 for a, b in zip(lengths, lengths[1:])):
            return False
    if lang in ("zh", "yue") and ratio <= .5 and sum(w["end"] - w["start"] < 100 for w in words)*3 >= len(words):
        return False
    return not any(b - a > 700 and (form in {"neutral", "closed"} or p == "W")
                   for w in words for a, b, p, form, _ in w["phones"])


def refine_joins(rows, scripts, ids, probs, acoustic, ref):
    """Test adjacent Mandarin lines together, then verify both sides independently."""
    def usable(units):
        return units and all(p in ids for _, phones in units for p in phones)

    def align(a, b, units):
        return list(path(probs[a:b], ids, units, "zh", acoustic[0, a:b], ref, acoustic[2, a:b]))

    for i in range(len(rows)-1):
        left, right = rows[i:i+2]
        (l, first), (r, second) = scripts[i:i+2]
        if (l != "zh" or r != "zh" or not usable(first) or not usable(second)
                or left["end"] != right["start"] or left["baseEnd"] != right["baseStart"]):
            continue
        a, b = (left["start"]+9)//10, min(right["end"]//10, probs.shape[0])
        joint = align(a, b, first + second)
        cut = next((a+x for j, _, x, _, _ in joint if j == len(first)), None)
        old = right["start"] // 10
        if (cut is None or min(cut-a, b-cut) < 25 or abs(cut-old) < 10
                or abs(cut*10-right["baseStart"]) > 750 or abs(cut-old) > 75):
            continue
        before = (hits(align(a, old, first)), hits(align(old, b, second)))
        after = (hits(align(a, cut, first)), hits(align(cut, b, second)))
        if min(after) and sum(after) >= sum(before)+2 and all(x >= y for x, y in zip(after, before)):
            left["end"] = right["start"] = cut * 10
            for row in (left, right):
                if "复核连句" not in row["flags"]:
                    row["flags"].append("复核连句")


def emphasis_spans(words, lang=None):
    glides = {"W"}
    if lang == "yue":
        from cantonese_phones import GLIDES
        glides = GLIDES
    # Emphasis belongs to the vowel attack, not to the entire held word.
    spans = []
    for w in words:
        if w.get("accent"):
            for a, b, phone, form, _ in w["phones"]:
                if phone not in glides and form not in ("neutral", "closed") and b-a >= 60:
                    spans.append([a, min(b, a+340)])
                    break
    return spans


# Only the phone boundary is measured. Keep the nucleus through the note,
# then ease toward the second vowel without extending into the next phone.
_OFFGLIDES = {"EY": "wide", "AY": "wide", "OY": "wide", "OW": "round", "AW": "round"}


def mouth_cues(words, lang):
    cues = []
    for word in words:
        for start, stop, phone, form, _ in word["phones"]:
            if form == "neutral":
                continue
            glide = _OFFGLIDES.get(phone) if lang == "en" else None
            medial = None
            if lang == "yue":
                from cantonese_phones import transition
                medial, form, glide = transition(phone)
            elif lang == "zh" and phone in _FINALS:
                medial, form, glide = _FINALS[phone]
            elif lang == "ja" and phone.startswith(("w", "y")):
                medial = "round" if phone[0] == "w" else "wide"
            # Keep at least 45% of the phone for its vowel. On a fast
            # syllable the attack/release vanishes before it could settle.
            duration = stop - start
            attack = min(110, duration // 4)
            tail = min(180, duration * 3 // 10)
            if medial and medial != form and attack >= 75:
                cues.append([start, start + attack, medial])
                start += attack
            if glide and tail >= 100:
                cues.append([start, stop - tail, form])
                cues.append([stop - tail, stop, glide])
            else:
                cues.append([start, stop, form])
    return cues


def analyze_phones(data, lead, root, *, fixed_lines=False, cantonese=False):
    # Dependencies and models are installed separately from the website.
    lab = root.parents[2]
    deps = lab / "cache/lyric-phones"
    sys.path[:0] = [str(lab / "cache/lyric-ort"), str(deps)]
    lex = dictionary(deps / "cmudict/data/cmudict.dict")
    rows = data["rows"]
    # Never align the translation on bilingual tracks. Pure kanji lines
    # follow Japanese only when kana dominate the original lyric lines.
    texts = [unicodedata.normalize("NFKC", row["lines"][0]) for row in rows]
    count = sum(bool(KANA.search(text)) for text in texts)
    japanese = bool(count and (root / "ja.npz").is_file())
    if japanese:
        folder = lab / "cache/lyric-ja"
        sys.path[:0] = [str(folder / "aligner"), str(folder)]
    # A Han-only lyric cannot reliably distinguish Cantonese from Mandarin.
    # Use a recording-specific LRC hint, not a title or a singer whitelist.
    cantonese = cantonese or any(tag.lower() == "[language:yue]" for tag in data.get("tags", ()))
    if cantonese:
        sys.path.insert(0, str(lab / "cache/lyric-yue"))
    scripts = [pronunciation(text, lex, japanese=japanese, cantonese=cantonese,
                             kanji=not cantonese and count * 2 > len(texts))
               for text in texts]
    audio, rate = sf.read(lead, dtype="float32", always_2d=True)
    audio = resample_poly(audio.mean(axis=1), 16000, rate)
    acoustic = features(audio)
    rms = acoustic[0]
    ref = max(float(np.percentile(rms, 95)), 1e-6)
    occupied = np.zeros(len(rms), dtype=bool)
    tracks = []
    for lang in ("en", "zh", "ja", "yue"):
        if not any(language == lang and units for language, units in scripts):
            continue
        ids, probs = classify(audio, root, lang)
        if lang == 'zh' and not fixed_lines:
            refine_joins(rows, scripts, ids, probs, acoustic, ref)
        for line, (row, (language, units)) in enumerate(zip(rows, scripts)):
            if language != lang or not units:
                continue
            a, b = (row["start"]+9)//10, min(row["end"]//10, len(rms))
            unknown = [w for w, phones in units if not phones or any(p not in ids for p in phones)]
            if unknown:
                row["unknown"] = unknown
                continue
            phones = align_line(probs[a:b], ids, units, lang, rms[a:b], ref, acoustic[2, a:b])
            if not phones:
                continue
            words = []
            for j, phone, left, right, support in phones:
                frm, to = (a+left)*10, (a+right)*10
                occupied[a+left:a+right] = True
                if j == len(words):
                    words.append(dict(text=units[j][0], start=frm, phones=[]))
                words[j]["end"] = to
                words[j]["phones"].append([frm, to, phone, shape(phone, lang), round(support, 3)])
            ratio = hits(phones) / len(phones)
            row["support"] = round(ratio, 3)
            row["words"] = words
            if lang == "yue":
                from cantonese_phones import limit_glides
                limit_glides(words)
            accents(words, acoustic, ref)
            if not reliable(words, lang, ratio, max(rms[a:b]) / ref):
                continue
            cues = mouth_cues(words, lang)
            if cues:
                tracks.append([line, cues, emphasis_spans(words, lang)])
        del probs
    kept = {line for line, _, _ in tracks}
    candidates = breaths(acoustic, occupied, ref)
    for i, row in enumerate(rows):
        if i not in kept:
            row["flags"].append("核对发音")
            candidates = [[a, b] for a, b in candidates if b <= row["start"] or a >= row["end"]]
    data["performance"] = dict(rows=sorted(tracks), breaths=candidates)
