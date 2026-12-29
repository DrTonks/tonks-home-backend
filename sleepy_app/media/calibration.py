"""Local-worker calibration queue. The uploaded audio, LRC and automatic mix
envelope remain the fallback; a sidecar publishes a complete replacement pair.
"""
from base64 import b64decode
from bisect import bisect_left
from contextlib import closing, contextmanager
from functools import lru_cache
from hashlib import sha256
import json
import logging
import re
import secrets
import sqlite3
import time

from .lipsync import fingerprint, FPS, MAX_FRAMES
from .lyrics import MAX_LYRICS_BYTES, decode_lyrics, normalize_lyrics
from .recording_cues import RECORDINGS, VOCALISES, calibrated_lyrics

LOG = logging.getLogger(__name__)
LEASE_SECONDS = 3600
MAX_BODY = MAX_LYRICS_BYTES * 3 + 128 * 1024
NAME = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,245}\.(?:mp3|wav|ogg|flac|m4a|aac)", re.I | re.ASCII)
LEGACY_NAME = re.compile(r"mp3_[0-9a-f]{8}", re.ASCII)
TIME = re.compile(r"\[([0-9]{1,4}):([0-5]?[0-9])(?:[.:]([0-9]{1,3}))?\]")
EXACT = re.compile(r"\[([0-9]{2}):([0-5][0-9])\.([0-9]{3})\](.*)")
TAG = re.compile(r"\[(?:(?:ar|ti|al):[^\[\]\r\n]+|tonks-ai:[01]|language:yue)\]", re.I)
MULTIPLE = re.compile(r"[,，、/&＆;；×]|\s+(?:feat\.?|featuring|ft\.?|x|and)\s+", re.I)


class Conflict(Exception):
    """The request names an expired task or a different recording."""


def source_timeline(raw):
    """Match lyric_studio's credit filtering without changing the original LRC or its hash."""
    return normalize_lyrics("source.lrc", raw).decode("utf-8")


def _lyric_policy(raw):
    """Return (may serve an imported result, may submit to the solo worker)."""
    try:
        source = source_timeline(raw)
    except ValueError:
        return False, False
    if (not TIME.search(source) or "[tonks-duet-" in source.lower()
            or re.search(r"\[offset:\s*[+-]?0*[1-9]", source, re.I)):
        return False, False
    artists = re.findall(r"\[ar:([^\]\n]*)\]", source, re.I)
    return True, not any(MULTIPLE.search(a) for a in artists)


@lru_cache(maxsize=256)
def _file_policy(path, signature):
    # Only cache the two flags, keyed by the same file identity used for
    # invalidation. Do not reread every active LRC on each public list.
    with path.open("rb") as stream:
        return _lyric_policy(stream.read(MAX_LYRICS_BYTES + 1))


def eligible(song, raw):
    return bool(raw and not MULTIPLE.search(song.get("artist") or "") and _lyric_policy(raw)[1])


def millis(tag):
    m, s, fraction = tag[:3]
    return (int(m) * 60 + int(s)) * 1000 + int((fraction or "").ljust(3, "0"))


def original_rows(source):
    """Mirror parseLRC / lyric_studio. Close bilingual timestamps merge only
    in ordinary LRC, never across a rest or in a precise timeline.
    """
    entries = []
    tags = []
    for line in source.splitlines():
        if TAG.fullmatch(line.strip()):
            tags.append(line.strip())
            continue
        value = TIME.sub("", line).strip()
        entries.extend((millis(tag), value) for tag in TIME.findall(line))
        if len(entries) > 20000:
            raise ValueError("too many cues")
    exact = source.startswith("[tonks-srt:1]\n")
    rows = {}
    anchor = None
    for start, value in sorted(entries, key=lambda item: item[0]):
        if not exact and value and anchor is not None and start - anchor < 50 and rows[anchor]:
            start = anchor
        group = rows.setdefault(start, {})
        if value:
            group[value] = None
        anchor = start
    # Blank timestamps delimit explicit rests. Protect both edges even if
    # the candidate omits a blank stamp or moves the following lyric earlier.
    starts = list(rows)
    result = []
    for i, stamp in enumerate(starts):
        if not rows[stamp]:
            continue
        after_rest = i > 0 and not rows[starts[i - 1]]
        following = starts[i + 1] if i + 1 < len(starts) else None
        rest = following if following is not None and not rows[following] else None
        result.append((stamp, list(rows[stamp]), after_rest, rest))
    return tags, result


VOICE_MARKER = b"[tonks-voice-v1:"
FORMS = {"closed", "round", "oval", "open", "wide", "soft"}


def plain_lyrics(text):
    """Never inherit generated timings when replacing just the audio."""
    return b"".join(line for line in text.splitlines(keepends=True) if not line.startswith(VOICE_MARKER))


def audio_digest(source):
    h = sha256()
    with source.open("rb") as stream:
        for block in iter(lambda: stream.read(262144), b""):
            h.update(block)
    return h.hexdigest()


def with_performance(text, performance, actual, count, approved=()):
    """One bounded trailer travels atomically with the approved lyrics and envelope."""
    if performance is None:
        return text
    if not isinstance(performance, dict) or set(performance) - {"rows", "breaths", "vocalises"}:
        raise ValueError("invalid performance")
    if not {"rows", "breaths"} <= performance.keys():
        raise ValueError("invalid performance")

    def check(spans, lo, hi, shapes=False):
        if not isinstance(spans, list) or len(spans) > 4096:
            raise ValueError("invalid spans")
        for span in spans:
            if (not isinstance(span, list) or len(span) != (3 if shapes else 2)
                    or any(type(t) is not int for t in span[:2]) or not lo <= span[0] < span[1] <= hi
                    or (shapes and (not isinstance(span[2], str) or span[2] not in FORMS))):
                raise ValueError("invalid performance interval")
            lo = span[1]

    duration = (count * 1000 + FPS - 1) // FPS
    check(performance["breaths"], 0, duration)
    vocalises = performance.get("vocalises", [])
    check(vocalises, 0, duration, True)
    if len(vocalises) > len(approved):
        raise ValueError("unapproved vocalise")
    rows = performance["rows"]
    if not isinstance(rows, list) or len(rows) > len(actual) or not (rows or vocalises):
        raise ValueError("invalid performance rows")
    breaths = performance["breaths"]
    starts = [a for a, _ in breaths]
    covered = set()

    def exclude_breath(a, b):
        i = bisect_left(starts, b)
        if i and breaths[i-1][1] > a:
            raise ValueError("breath overlaps sung material")

    last = -1
    for item in rows:
        if (not isinstance(item, list) or len(item) != 3 or type(item[0]) is not int
                or not last < item[0] < len(actual) or not item[1]):
            raise ValueError("invalid performance index")
        last, phones, accents = item
        start, end, _ = actual[last]
        check(phones, start, end, True)
        check(accents, start, end)
        covered.add(last)
        for a, b, *_ in phones + accents:
            exclude_breath(a, b)
    for i, (start, end, _) in enumerate(actual):
        if i not in covered:
            exclude_breath(start, end)
    for cue in vocalises:
        start, end, _ = cue
        if cue not in approved or not any(
            left[1] <= start and end <= right[0] for left, right in zip(actual, actual[1:])
        ):
            raise ValueError("vocalise outside approved lyric gap")
        exclude_breath(start, end)
    data = json.dumps(performance, separators=(",", ":")).encode("ascii")
    result = text.rstrip(b"\n") + b"\n" + VOICE_MARKER + data + b"]\n"
    if len(data) > 512 * 1024 or len(result) > MAX_LYRICS_BYTES:
        raise ValueError("oversized performance")
    return result


def validate_result(raw, body, count, approved=()):
    """Only time edits are permitted. Empty stamps delimit real rests."""
    text, encoded = body.get("lyrics"), body.get("frames")
    if not isinstance(text, str) or not isinstance(encoded, str) or len(encoded) > 2 * MAX_FRAMES:
        raise ValueError("missing or invalid result")
    frames = b64decode(encoded, validate=True)
    if not frames or abs(len(frames) - count) > 1:
        raise ValueError("expected a 24 Hz envelope matching the recording")
    frames = frames[:count].ljust(count, b"\0")
    tags, original = original_rows(source_timeline(raw))
    result = decode_lyrics(text.encode("utf-8"))
    lines = result.strip().split("\n")
    header = ["[tonks-srt:1]", *tags]
    if lines[:len(header)] != header:
        raise ValueError("missing precise timestamps or changed metadata")
    slots = {}
    previous = -1
    for line in lines[len(header):]:
        match = EXACT.fullmatch(line)
        if not match or TIME.search(match[4]):
            raise ValueError("invalid precise timeline")
        stamp = millis(match.groups())
        value = match[4].strip()
        if (stamp < previous or stamp * FPS > count * 1000 + FPS
                or (stamp == previous and (not value or not slots[stamp]))):
            raise ValueError("unordered or out-of-bounds timestamps")
        group = slots.setdefault(stamp, [])
        if value:
            group.append(value)
        previous = stamp
    actual = [(a, b, words) for (a, words), b in zip(slots.items(), list(slots)[1:]) if words]
    if not actual or len(actual) != len(original) or slots[previous]:
        raise ValueError("missing lyrics or final end stamp")
    # Current workers explicitly request immediate activation. Older clients
    # omitting this field must not silently change their publication policy.
    review = body.get("review", True)
    if type(review) is not bool:
        raise ValueError("invalid review flag")
    # Unscored gaps stay silent. A reviewed wordless lead may only drive its own frames.
    allowed = bytearray(count)
    for (a, b, lines), (start, wanted, after_rest, rest) in zip(actual, original):
        if lines != wanted:
            raise ValueError("lyrics or translations changed")
        if (after_rest and a < start) or (rest is not None and b > rest):
            raise ValueError("calibration overlaps an explicit rest")
        # The worker only refines nearby boundaries (up to 750 ms). Larger
        # jumps can indicate a mismatched timeline, not a missing phoneme.
        if abs(start - a) > 1000:
            raise ValueError("excessive lyric start drift")
        first = (a * FPS + 999) // 1000
        stop = min(count, (b * FPS + 999) // 1000)
        if stop <= first:
            raise ValueError("cue shorter than a playable frame")
        allowed[first:stop] = frames[first:stop]
    performance = body.get("performance")
    annotated = with_performance(result.encode("utf-8"), performance, actual, count, approved)
    if not any(allowed):
        raise ValueError("empty voice")
    for a, b, _ in (performance or {}).get("vocalises", []):
        first, stop = (a * FPS + 999) // 1000, (b * FPS + 999) // 1000
        if not any(frames[first:stop]):
            raise ValueError("empty vocalise")
        allowed[first:stop] = frames[first:stop]
    if allowed != frames:
        raise ValueError("mouth movement during a rest")
    return annotated, frames, "review" if review else "active"


def digest(*parts):
    return sha256("\0".join(parts).encode()).hexdigest()[:32]


class Calibration:
    def __init__(self, cache):
        self.cache = cache
        self.db = cache.db.with_name("calibration.sqlite3")

    def _sources(self, name, *, strict=False):
        """The digest binds a sidecar to one recording. Queue permission is separate."""
        if not isinstance(name, str) or not (NAME.fullmatch(name) or LEGACY_NAME.fullmatch(name)):
            return None, False
        audio = fingerprint(self.cache.music / name)
        path = self.cache.music / (name + ".lrc")
        lyrics = fingerprint(path)
        if not audio or not lyrics:
            return None, False
        try:
            readable, solo = _file_policy(path, lyrics)
        except OSError:
            if strict:
                raise
            return None, False
        if not readable:
            return None, False
        return digest(name, audio, lyrics), solo and name not in RECORDINGS and not LEGACY_NAME.fullmatch(name)

    def manual_source(self, name, *, strict=False):
        """For an offline import only. Never authorizes a queue operation."""
        return self._sources(name, strict=strict)[0]

    def source(self, name):
        source, allowed = self._sources(name)
        return source if allowed else None

    def mark_upload(self, song, raw):
        if eligible(song, raw):
            source = self.source(song["filename"])
            if source:
                # This private marker is committed atomically with the upload.
                song["_calibrationSource"] = source

    def _active(self, name=None, *, strict=False):
        """Read only. Failure of the optional sidecar must not block playback."""
        if not self.db.is_file():
            return []
        query = "SELECT name,source,base,version" + (",lyrics,frames" if name else "")
        query += " FROM jobs WHERE status='active'" + (" AND name=?" if name else "")
        try:
            with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True, timeout=.05)) as db:
                return db.execute(query, (name,) if name else ()).fetchall()
        except sqlite3.Error as exc:
            if strict:
                raise
            LOG.warning("Calibration unavailable: %s", exc)
            return []

    def versions(self, metadata):
        return {name: version for name, source, base, version in self._active()
                if name in metadata and base == metadata[name][0] and source == self.manual_source(name)}

    def read(self, name, base=None, *, strict=False):
        if not name:
            return None
        for _, source, expected, version, text, frames in self._active(name, strict=strict):
            if source != self.manual_source(name, strict=strict):
                continue
            if base == expected or (base is None and self.cache.matches_version(name, expected, strict=strict)):
                return version, text, frames
        return None

    @contextmanager
    def hold_updates(self):
        """Prevent job approval between snapshot and playlist commit, even across processes."""
        if not self.db.is_file():
            yield
            return
        with closing(sqlite3.connect(self.db, timeout=.1)) as db:
            db.execute("BEGIN IMMEDIATE")
            yield  # No writes here. Closing releases the reservation.

    def current_lyrics(self, name):
        """Snapshot the timeline the player actually receives, including approved edits."""
        path = self.cache.music / (name + '.lrc')
        if not path.is_file():
            return None
        active = self.read(name, strict=True)
        if active:
            return plain_lyrics(active[1])
        corrected = calibrated_lyrics(name, self.cache.music, self.cache, strict=True)
        return corrected if corrected is not None else path.read_bytes()

    def forget(self, name):
        if self.db.is_file():
            try:
                with closing(sqlite3.connect(self.db)) as db, db:
                    db.execute("DELETE FROM jobs WHERE name=?", (name,))
            except sqlite3.Error as exc:
                LOG.warning("Could not forget calibration: %s", exc)

    def _source_text(self, name):
        with (self.cache.music / (name + ".lrc")).open("rb") as f:
            return f.read(MAX_LYRICS_BYTES + 1)

    def _jobs(self, db, action, requested):
        tracks = json.loads(self.cache.data_file.read_text(encoding="utf-8")).get("music_files", [])
        current = self.cache.metadata()
        now = int(time.time())
        for song in tracks:
            name = song.get("filename", "")
            if action not in ("list", "claim") and name != requested:
                continue
            source, allowed = self._sources(name)
            if not source:
                continue
            base, duration = current.get(name, ("", 0))
            row = db.execute("SELECT status,version,lease,expires FROM jobs WHERE name=? AND source=? "
                             "AND (base=? OR status='disabled')", (name, source, base)).fetchone()
            status = "pending" if source == song.get("_calibrationSource") else "available"
            if not base:
                status = "waiting"
            version = digest(source, base, status)
            lease, expires = None, 0
            if row and base:
                status, version, lease, expires = row
                if status == "working" and expires <= now:
                    status = "pending"
            if action == "claim" and status != "pending":
                continue
            # A matching active import can be seen and disabled. Never let a
            # stale marker, existing job or disabled import bypass solo limits.
            if not allowed or MULTIPLE.search(song.get("artist") or ""):
                if status != "active" or action not in ("list", "disable"):
                    continue
            job = dict(filename=name, title=song.get("title") or "", artist=song.get("artist") or "",
                       status=status, version=version, frameCount=round(duration * FPS))
            if status == "working":
                job["leaseUntil"] = expires
            yield job, source, base, lease

    def dispatch(self, body):
        action = body.get("action")
        if action not in ("claim", "list", "enqueue", "submit", "fail", "retry", "approve", "disable"):
            raise ValueError("unknown calibration action")
        self.db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db)) as db, db:
            db.execute("""CREATE TABLE IF NOT EXISTS jobs(
                name TEXT PRIMARY KEY, source TEXT NOT NULL, base TEXT NOT NULL,
                version TEXT NOT NULL, status TEXT NOT NULL, lease TEXT, expires INTEGER,
                lyrics BLOB, frames BLOB)""")
            # A different process can poll at the same time. Never hold the
            # playlist lock while hashing audio or processing a worker result.
            if action != "list":
                db.execute("BEGIN IMMEDIATE")
            jobs = self._jobs(db, action, body.get("filename"))
            if action == "list":
                return {"jobs": [job for job, *_ in jobs]}
            item = next(jobs, None)
            if item is None:
                if action == "claim":
                    return {"job": None}
                raise Conflict("recording no longer eligible")
            job, source, base, token = item
            name = job["filename"]
            status = job["status"]
            if action != "claim" and body.get("version") != job["version"]:
                raise Conflict("stale calibration version")
            version = secrets.token_hex(16)
            result = {}
            lease = expires = lyrics = frames = None
            if action == "claim":
                lease, expires = secrets.token_hex(16), int(time.time()) + LEASE_SECONDS
                audio_sha = audio_digest(self.cache.music / name)
                status = "working"
                result["job"] = dict(job, status=status, version=version, lease=lease, leaseUntil=expires,
                                     audioSha256=audio_sha, lyricsSha256=sha256(self._source_text(name)).hexdigest())
                if audio_sha in VOCALISES:
                    result["job"]["vocalises"] = VOCALISES[audio_sha]
            elif action in ("submit", "fail"):
                if status != "working" or body.get("lease") != token:
                    raise Conflict("stale calibration lease")
                status = "failed"
                if action == "submit":
                    # Do not trust an audio identifier or permission supplied by the worker.
                    perf = body.get("performance")
                    approved = ()
                    if isinstance(perf, dict) and perf.get("vocalises"):
                        approved = VOCALISES.get(audio_digest(self.cache.music / name), ())
                    lyrics, frames, status = validate_result(self._source_text(name), body, job["frameCount"], approved)
            elif action == "approve" and status == "review":
                status = "active"
                lyrics, frames = db.execute("SELECT lyrics,frames FROM jobs WHERE name=?", (name,)).fetchone()
            elif action == "enqueue" and status == "available":
                status = "pending"
            elif action == "retry" and status in ("review", "failed", "disabled"):
                status = "pending"
            elif action == "disable" and status not in ("available", "waiting", "disabled"):
                status = "disabled"
            else:
                raise Conflict("action not allowed for current calibration status")
            current = self.manual_source(name) if action == "disable" else self.source(name)
            if (source != current or not self.cache.matches_version(name, base)
                    or name not in self.cache.names()):
                raise Conflict("source changed")
            db.execute("""INSERT OR REPLACE INTO jobs
                          (name,source,base,version,status,lease,expires,lyrics,frames)
                          VALUES (?,?,?,?,?,?,?,?,?)""",
                       (name, source, base, version, status, lease, expires, lyrics, frames))
            return result or {"status": status, "version": version}
