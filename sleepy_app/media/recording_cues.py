"""Non-destructive corrections for pre-SRT releases with isolated lead stems.

Old timestamps, not translated song titles, identify the vocal phrases. Both
the audio version and the entire lyric file must match. Editing the LRC, or
uploading a new recording, automatically retires these corrections.
"""
from hashlib import sha256
from pathlib import Path
import re

from sleepy_app.media.lyrics import _tag


# Reviewed wordless lead in media milliseconds, keyed by the full audio SHA-256.
# Never turn every detected voice in a rest into singing (choir, breaths, noise).
# Cue boundaries must also fit a gap in the current aligned lyrics.
VOCALISES = {
    # Talking to the Moon, Nichika, wordless bridge.
    "9a68c347c823dfe04d8d2918ddb24530ee915106678f4e344acd50ca213b4420": [
        [160370, 163090, "round"], [163710, 165610, "round"],
    ],
}


# filename -> (audio version, LRC fingerprint, measured phrase ends in ms).
# Instrumental and backing-only gaps must also stop the mixed vocal envelope.
RECORDINGS = {
    "Talking_to_the_Moon_-_AI_-_4_-_bf8df8a1.mp3": (
        "729847f8f527fbc7d1d9",
        "6dd20fd4e44b6a6aff319d68c7f903002643fbb2e7f646b76fbff48e4a2e1eda",
        (18930, 32430, 50885, 58195, 74285, 91190, 105480, 130608,
         146000, 158350, 183187, 199269, 212310),
    ),
    "ECLIPSE_4a41e344.mp3": (
        "bedfcdd6098ca2074806",
        "0f68c199f82cd3da5208dd6b5fb712e36ab38d7b65da83402fff7ed0c732a197",
        (98900, 150100, 219600),
    ),
}


def calibrated_lyrics(filename, directory, lipsync, *, strict=False):
    recording = RECORDINGS.get(filename)
    if recording is None:
        return None
    version, digest, stops = recording
    if not lipsync.matches_version(filename, version, strict=strict):
        return None
    try:
        with (Path(directory) / (filename + ".lrc")).open("rb") as stream:
            raw = stream.read(65537)
    except OSError:
        if strict:
            raise
        return None
    if len(raw) > 65536 or sha256(raw).hexdigest() != digest:
        return None

    # Both approved files use fixed-width [mm:ss.mmm] tags. Keep translations
    # together, and omit the legacy JSON credits before the first cue.
    rows = [line for line in raw.decode("utf-8-sig").splitlines()
            if re.match(r"^\[\d{2}:\d{2}\.\d{3}\]", line)]
    rows.extend(_tag(value) for value in stops)
    rows.sort(key=lambda line: line[:11])
    return "\n".join(rows).encode("utf-8")
