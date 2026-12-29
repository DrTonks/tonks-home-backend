"""Offline Cantonese lyrics, in Jyutping. The timing evidence is approximate:
we project two existing phonetic classifiers, not a trained Cantonese model.
"""
from functools import lru_cache
import re
import unicodedata

import numpy as np


# Keep the vowel of a diphthong for the held note. Jyutping -i after eo
# actually rounds toward /y/. Do not spread the lips at the end of eoi.
_NUCLEI = {
    "aa": "open", "a": "soft", "e": "soft", "i": "wide", "o": "oval",
    "oe": "oval", "eo": "oval", "u": "round", "yu": "round",
}
_GLIDES = {"i": "wide", "u": "round"}
_ONSETS = set("b p m f d t n l g k ng gw kw w h z c s j".split())
_SYLLABLE = re.compile(r"(gw|kw|ng|[bpmfdtnlgkwhzcsj]?)(aa?|oe?|eo?|yu|u|i)(ng|[iumnptk]?)[1-6]")
# Distinguish syllabic ng from the velar nasal onset. Syllabic m already
# has the same lip seal as the onset or coda.
_SYLLABIC = {"m": ("m",), "ng": ("ng=",), "hm": ("h", "m"), "hng": ("h", "ng=")}
_FORMS = {"b": "closed", "p": "closed", "m": "closed", "ng=": "soft",
          "gw": "round", "kw": "round", "w": "round", "j": "wide"}
_TRANSITIONS = {v: (None, form, None) for v, form in _NUCLEI.items()}
for _rhyme in "aai aau ai au ei eu iu oi ou ui eoi".split():
    _release = "round" if _rhyme == "eoi" else _GLIDES[_rhyme[-1]]
    _TRANSITIONS[_rhyme] = (None, _NUCLEI[_rhyme[:-1]], _release)
for _rhyme in "aan aang an ang en eng in ing on ong un ung oen oeng eon yun".split():
    _base = _rhyme.rstrip("ng")
    _TRANSITIONS[_rhyme] = (None, _NUCLEI[_base], "soft" if _base in {"aa", "i"} else None)


GLIDES = frozenset(("gw", "kw", "w", "j"))


def nucleus(phone):
    return phone in _TRANSITIONS or phone == "ng="


def limit_glides(words):
    """A rounded/spread onset leads into the note, never holds it."""
    for word in words:
        phones = word["phones"]
        for left, right in zip(phones, phones[1:]):
            if left[2] in GLIDES and nucleus(right[2]) and left[1] == right[0]:
                left[1] = right[0] = min(left[1], left[0] + 110)


def shape(phone):
    if phone in _TRANSITIONS:
        return _TRANSITIONS[phone][1]
    return _FORMS.get(phone, "neutral")


def transition(phone):
    return _TRANSITIONS.get(phone, (None, shape(phone), None))


def phones(syllable):
    """Lexical tone is not a timing constraint on sung notes."""
    if syllable[:-1] in _SYLLABIC and syllable[-1] in "123456":
        return list(_SYLLABIC[syllable[:-1]])
    match = _SYLLABLE.fullmatch(syllable)
    if not match:
        return []
    onset, nucleus, coda = match.groups()
    # Model lip closure separately even on short final -m and unreleased
    # -p. Stops -t/-k have no corresponding lip seal.
    tail = [coda] if coda in ("m", "p", "t", "k") else []
    rhyme = nucleus if tail else nucleus + coda
    if rhyme not in _TRANSITIONS:
        return []
    return ([onset] if onset else []) + [rhyme] + tail


@lru_cache(maxsize=256)
def reading(text):
    import ToJyutping

    # Pass a whole line for phrase and polyphone disambiguation. Ignore
    # punctuation but never silently delete an unknown sung character.
    words = []
    for char, pronunciation in ToJyutping.get_jyutping_list(unicodedata.normalize("NFKC", text)):
        if not any(c.isalnum() for c in char):
            continue
        syllables = [phones(p) for p in (pronunciation or "").split()]
        if not syllables or not all(syllables):
            return []
        words.append((char, [p for seq in syllables for p in seq]))
    return words


# Mandarin distinguishes aspiration and most nasal finals. English adds
# evidence for velar nasals, final stops and glides lacking a Mandarin label.
# Divide each source class among alternatives so broad vowel evidence is
# not counted several times by the Viterbi solver. Unmapped mass stays unknown.
_ZH = {
    "b": "b", "p": "p", "m": "m", "f": "f", "d": "d", "t": "t", "n": "n ng ng=",
    "l": "l", "g": "g gw", "k": "k kw", "h": "h", "z": "z", "c": "c", "s": "s",
    "j": "z", "q": "c", "x": "s", "zh": "z", "ch": "c", "sh": "s",
    "a": "aa a", "ai": "aai ai", "ao": "aau au", "an": "aan an", "ang": "aang ang",
    "e": "a e eo", "ei": "ei", "en": "an en eon", "eng": "ang eng oeng", "ie": "j e",
    "i": "i j", "in": "in", "ing": "ing", "iou": "iu eu", "ian": "en", "iao": "iu",
    "o": "o oe", "ou": "ou", "ong": "ong ung", "uo": "o w", "uan": "on",
    "u": "u w", "ui": "ui", "un": "un", "ua": "w aa", "uai": "w aai",
    "v": "yu", "vn": "yun", "ve": "oe eoi", "van": "oen", "iong": "oeng",
}
_EN = {
    "B": "b", "P": "p b", "M": "m", "F": "f", "D": "d", "T": "t d", "N": "n",
    "L": "l", "G": "g gw", "K": "k g kw", "NG": "ng ng=", "HH": "h",
    "W": "w gw kw", "Y": "j", "S": "s z c", "Z": "z", "CH": "c", "JH": "z",
    "AA": "aa", "AE": "aa e", "AH": "a", "AW": "aau au", "AY": "aai ai",
    "EH": "e eu", "ER": "oe eo", "EY": "ei", "IY": "i iu", "IH": "i ing",
    "AO": "o on", "OW": "ou", "OY": "oi eoi", "UH": "u ung", "UW": "u yu",
}


def classify(audio, root):
    from phonetics import SIL, classify as scores

    labels = [SIL, "[UNK]", *sorted(_ONSETS | set(_TRANSITIONS) | {"ng="})]
    ids = {p: i for i, p in enumerate(labels)}
    out = np.zeros((len(audio) // 160, len(ids)), dtype=np.float32)
    for lang, mapping, weight in (("zh", _ZH, .55), ("en", _EN, .45)):
        names, probs = scores(audio, root, lang)
        if SIL not in names or len(probs) != len(out):
            raise ValueError("Unexpected phonetic model clock or silence label")
        pool = np.zeros((len(names), len(ids)), dtype=np.float32)
        for name, i in names.items():
            targets = [SIL] if name == SIL else mapping.get(name, "[UNK]").split()
            for target in targets:
                pool[i, ids[target]] = weight / len(targets)
        out += probs @ pool
    return ids, out
