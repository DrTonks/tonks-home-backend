"""Durable, incremental 24 Hz mouth-track cache. Run once with python -m sleepy_app.media.lipsync."""
from contextlib import closing
import argparse
import hashlib
import json
import logging
import os
from pathlib import Path
import signal
import stat
import sqlite3
import subprocess
import sys
import threading
import time

from sleepy_app.config import PROJECT_ROOT, Paths
from sleepy_app.media.mouth_track import FPS, MAX_FRAMES

LOG = logging.getLogger(__name__)
ALGORITHM = "centre-v1"
TIMEOUT = 120


def fingerprint(path):
    """Cheap on list/read. Same-name replacements must invalidate the old curve."""
    try:
        info = path.stat(follow_symlinks=False)
        if not stat.S_ISREG(info.st_mode):
            return None
    except OSError:
        return None
    return f"{ALGORITHM}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}:{info.st_ino}"


def isolated_frames(path):
    """A vocal stem can supply better cues than the backing mix. Verify both before reuse."""
    sidecar = path.with_name(path.name + ".mouth")
    if not sidecar.is_file():
        return None
    with sidecar.open("rb") as f:
        digest, frames = f.read(32), f.read(MAX_FRAMES + 1)
    if 0 < len(frames) <= MAX_FRAMES:
        check = hashlib.sha256()
        with path.open("rb") as audio:
            for block in iter(lambda: audio.read(262144), b""):
                check.update(block)
        check.update(frames)
        if check.digest() == digest:
            return frames
    LOG.warning("Ignoring mismatched stem track for %r", path.name)
    return None


def generate(path):
    """Keep decoding and numpy out of the web process and cap child runtime."""
    # FFmpeg creates scheduler threads even with a single decoder thread. Limit
    # glibc's per-thread arenas before exec so they fit under the worker's AS cap.
    env = dict(os.environ, OPENBLAS_NUM_THREADS="1", MKL_NUM_THREADS="1",
               OMP_NUM_THREADS="1", MALLOC_ARENA_MAX="1")
    with subprocess.Popen(
        [sys.executable, "-m", "sleepy_app.media.mouth_track", str(path)],
        cwd=PROJECT_ROOT, env=env, start_new_session=os.name == "posix",
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
    ) as proc:
        try:
            frames, errors = proc.communicate(timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            if os.name == "posix":
                os.killpg(proc.pid, signal.SIGKILL)
            else:
                proc.kill()
            proc.communicate()
            raise
    if proc.returncode or not 0 < len(frames) <= MAX_FRAMES:
        detail = errors[-250:].decode("utf-8", "replace").strip()
        raise ValueError(f"analysis failed ({proc.returncode}): {detail}")
    return frames


def create_table(db):
    db.execute("""CREATE TABLE IF NOT EXISTS tracks(
        name TEXT PRIMARY KEY, source TEXT NOT NULL, version TEXT, frames BLOB,
        failures INTEGER NOT NULL DEFAULT 0, retry_at REAL NOT NULL DEFAULT 0)""")


def store_frames(db, name, source, frames):
    version = hashlib.sha256(source.encode() + frames).hexdigest()[:20]
    db.execute("INSERT OR REPLACE INTO tracks(name,source,version,frames) VALUES(?,?,?,?)",
               (name, source, version, frames))


class LipSync:
    """music_files is the persistent work list. Only the background worker writes."""

    def __init__(self, music, data_file):
        self.music = Path(music).absolute()
        self.data_file = Path(data_file)
        self.db = self.music / ".lipsync" / "tracks.sqlite3"
        self.wake = threading.Event()

    def names(self):
        # Read an independent snapshot. Never mutate the HTTP runtime's data object.
        songs = json.loads(self.data_file.read_text(encoding="utf-8")).get("music_files", [])
        return list(dict.fromkeys(
            song["filename"] for song in songs
            if song.get("filename") and Path(song["filename"]).name == song["filename"]
            and song["filename"] not in {".", ".."} and "\\" not in song["filename"]
        ))

    def _read(self, sql, params=(), *, strict=False):
        if not self.db.is_file():
            return []
        try:
            with closing(sqlite3.connect(self.db.as_uri() + "?mode=ro", uri=True, timeout=.05)) as db:
                return db.execute(sql, params).fetchall()
        except sqlite3.Error as exc:
            if strict:
                raise
            LOG.warning("Music lip-sync cache unavailable: %s", exc)
            return []

    def metadata(self):
        # SQLite length(BLOB) reads the size without loading the audio envelope.
        # One byte per frame, including the padded final frame. The player
        # replaces this estimate once the decoder reports the actual duration.
        rows = self._read("SELECT name,source,version,length(frames) FROM tracks WHERE version IS NOT NULL")
        return {name: (version, count / FPS) for name, source, version, count in rows
                if count and 0 < count <= MAX_FRAMES and source == fingerprint(self.music / name)}

    def versions(self):
        return {name: info[0] for name, info in self.metadata().items()}

    def matches_version(self, name, version, *, strict=False):
        """Check a known recording without loading the playlist or audio frames."""
        return bool(self._read("SELECT 1 FROM tracks WHERE name=? AND source=? AND version=?",
                               (name, fingerprint(self.music / name), version), strict=strict))

    def read(self, name):
        if name not in self.names():
            return None
        rows = self._read("SELECT version,frames FROM tracks WHERE name=? AND source=? AND version IS NOT NULL",
                          (name, fingerprint(self.music / name)))
        return rows[0] if rows else None

    def _update(self, db, name, force, retry):
        # A SQLite reserved lock serializes CLI + service without blocking readers.
        # Only this cache uses the connection. No application data locks are held.
        db.execute("BEGIN IMMEDIATE")
        source = fingerprint(self.music / name)
        if not source:
            LOG.warning("Missing music file %r", name)
            return False
        previous = db.execute("SELECT version,failures,retry_at FROM tracks WHERE name=? AND source=?",
                              (name, source)).fetchone()
        if previous and not force:
            if previous[0]:
                return True
            if not retry and previous[2] > time.time():
                return False
        try:
            path = self.music / name
            frames = isolated_frames(path) or generate(path)
        except (OSError, ValueError, subprocess.SubprocessError) as exc:
            LOG.warning("Cannot generate music lip-sync for %r: %s", name, exc)
            # A failed forced rebuild must not throw away a valid existing curve.
            if not previous or not previous[0]:
                failures = (previous[1] if previous else 0) + 1
                retry_at = time.time() + min(3600, 60 * 2 ** min(failures - 1, 6))
                db.execute("INSERT OR REPLACE INTO tracks(name,source,failures,retry_at) VALUES(?,?,?,?)",
                           (name, source, failures, retry_at))
            return False
        if fingerprint(self.music / name) != source or name not in self.names():
            return False
        store_frames(db, name, source, frames)
        LOG.info("Music lip-sync ready: %r (%d bytes)", name, len(frames))
        return True

    def sync(self, force=False, retry=False):
        names = self.names()
        if not names and not self.db.exists():
            return 0
        self.db.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.db, timeout=TIMEOUT + 5)) as db:
            create_table(db)
            failures = 0
            for name in names:
                with db:
                    if not self._update(db, name, force, retry):
                        failures += 1
            with db:
                db.execute("BEGIN IMMEDIATE")
                live = set(self.names())
                stale = [(name,) for name, in db.execute("SELECT name FROM tracks") if name not in live]
                db.executemany("DELETE FROM tracks WHERE name=?", stale)
            return failures

    def _loop(self):
        while True:
            self.wake.clear()
            try:
                self.sync()
            except Exception:
                LOG.exception("Music lip-sync scan failed, will retry")
            self.wake.wait(60)

    def start(self):
        threading.Thread(name="music-lipsync", target=self._loop, daemon=True).start()


def main():
    from sleepy_app.common.environment import load_env_file
    load_env_file(os.environ.get("SLEEPY_ENV_FILE") or None)
    paths = Paths.from_env()
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--music-dir", type=Path, default=paths.music)
    parser.add_argument("--data-file", type=Path, default=paths.data_file)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--force", action="store_true", help="regenerate even valid tracks")
    mode.add_argument("--status", action="store_true", help="show readiness without running analysis")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    cache = LipSync(args.music_dir, args.data_file)
    failures = 0 if args.status else cache.sync(force=args.force, retry=True)
    names = cache.names()
    versions = cache.versions()
    ready = sum(name in versions for name in names)
    print(f"Ready: {ready}/{len(names)}")
    return int(bool(failures) or ready != len(names))


if __name__ == "__main__":
    sys.exit(main())
