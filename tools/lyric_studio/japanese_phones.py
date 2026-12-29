"""Offline Japanese lyrics. The local OpenJTalk dictionary supplies readings.
Toki's 10 ms singing classifier supplies the evidence for the shared decoder.
"""
from functools import lru_cache

import numpy as np


def phones(tokens):
    """Convert OpenJTalk's palatalized onsets and glides to Toki's inventory."""
    result = []
    glide = ""
    for token in tokens:
        if token in {"pau", "sil"}:
            continue
        p = token if token == "N" else token.lower()
        if p.endswith(("y", "w")):
            if glide:
                return []
            if p[:-1]:
                result.append(p[:-1])
            glide = p[-1]
        elif p in {"a", "i", "u", "e", "o"}:
            result.append(glide + p)
            glide = ""
        elif glide:
            return []
        else:
            result.append(p)
    return [] if glide else result


@lru_cache(maxsize=256)
def reading(text):
    import pyopenjtalk

    # One dictionary pass also preserves the Japanese surface text for review.
    # No optional reading models, Sudachi dictionary downloads or network use.
    tokens = pyopenjtalk.g2p_mapping(text, use_sudachi_kanji_yomi=False, predict_nani=False)
    words = []
    for word in tokens:
        unit = word["surface"].strip()
        if not unit or not any(c.isalpha() for c in unit):
            continue
        seq = phones(word["phonemes"])
        if not seq:
            return []
        words.append((unit, seq))
    return words


def classify(audio, weights):
    # Always pass an explicit file. The upstream default fetches a model.
    from hinase_toki.song import _align

    net = _align.Aligner(weights)
    names = list(_align.CLASSES)
    if names[-2:] != ["SP", "AP"]:
        raise ValueError("Unexpected Japanese silence labels")
    ids = {p: i for i, p in enumerate(names[:-2] + ["[SIL]"])}
    n = len(audio) // 160
    out = np.empty((n, len(ids)), dtype=np.float32)
    for first in range(0, n, 1000):
        last = min(n, first + 1000)
        left, right = max(0, first - 80), min(n, last + 80)
        feats = _align.features(audio[left * 160:right * 160], sr=16000)
        prob = np.exp(net.logp(feats)[first - left:last - left])
        if prob.shape != (last - first, len(names)) or not np.isfinite(prob).all():
            raise ValueError("Invalid Japanese phoneme scores")
        out[first:last, :-1] = prob[:, :-2]
        out[first:last, -1] = prob[:, -2:].sum(axis=1)
    return ids, out
