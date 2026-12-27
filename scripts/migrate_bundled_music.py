"""One-time, offline import of the old frontend recordings. Dry run by default."""
import argparse
from contextlib import ExitStack, closing
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import uuid

from sleepy_app.common.data import data
from sleepy_app.common.environment import load_env_file
from sleepy_app.config import Paths
from sleepy_app.media.calibration import Calibration
from sleepy_app.media.lipsync import LipSync, MAX_FRAMES, create_table, fingerprint, store_frames


MANIFEST = Path(__file__).with_name("bundled_music.json")


def migrate(cache, assets, *, apply=False, manifest=MANIFEST):
    """Run with the app and workers stopped. Never recreate a deleted recording."""
    source = cache.data_file.read_bytes()
    config = json.loads(source)
    tracks = config["music_files"]
    completed = set(config.get("music_imports", []))
    package = json.loads(manifest.read_text(encoding="utf-8"))
    calibration = Calibration(cache)
    pending = []
    revised = []
    actions = []

    def read_asset(name):
        payload = (assets / name).read_bytes()
        if hashlib.sha256(payload).hexdigest() != package["sha256"][name]:
            raise ValueError(f"Wrong asset: {name}")
        return payload

    for track in tracks:
        revised.append(track)
        parent = track["filename"]
        if parent in package["legacyAi"] and "isAiCover" not in track:
            track["isAiCover"] = True
            actions.append(f"Tag AI: {parent}")
        for take in package["groups"].get(parent, []):
            key = f"bundled:{parent}:{take['id']}"
            if key in completed:
                continue
            if track.get("versionOf") or not fingerprint(cache.music / parent):
                raise ValueError(f"Missing original: {parent}")
            artist = take["artist"]
            if any((item.get("versionOf") or item["filename"]) == parent and
                   item.get("artist", "").strip().casefold() == artist.strip().casefold()
                   for item in tracks):
                raise ValueError(f"Duplicate singer in {parent}: {artist}")
            audio = read_asset(take["audio"])
            mouth = read_asset(take["mouth"])
            if not 0 < len(mouth) <= MAX_FRAMES:
                raise ValueError(f"Invalid mouth track: {key}")
            overrides = track.get("_performanceCovers", {})
            custom = overrides.pop(take["id"], None)
            if not overrides:
                track.pop("_performanceCovers", None)
            if custom:
                if Path(custom).name != custom or not custom.startswith(parent + ".cover"):
                    raise ValueError(f"Invalid cover: {custom}")
                cover = (cache.music / custom).read_bytes()
            else:
                cover = read_asset(take["cover"])
            name = f"music_{uuid.uuid4().hex}.mp3"
            cover_name = name + ".cover" + Path(custom or take["cover"]).suffix
            revised.append(dict(filename=name, versionOf=parent, title=track["title"], artist=artist,
                                isAiCover=take["isAiCover"], recordingId=key, cover=cover_name))
            check = hashlib.sha256(audio)
            check.update(mouth)
            files = {name: audio, cover_name: cover, name + ".mouth": check.digest() + mouth}
            lyrics = calibration.current_lyrics(parent)
            if lyrics is not None:
                files[name + ".lrc"] = lyrics
            pending.append((name, mouth, files))
            completed.add(key)
            actions.append(f"Import {key} ({len(audio)} bytes, {len(mouth)} frames)")

    if not apply or not actions:
        return actions
    config["music_files"] = revised
    config["music_imports"] = sorted(completed)
    with ExitStack() as rollback:
        if pending:
            cache.db.parent.mkdir(exist_ok=True)
            with closing(sqlite3.connect(cache.db)) as db, db:
                create_table(db)
                for name, mouth, files in pending:
                    for filename, payload in files.items():
                        path = cache.music / filename
                        with path.open("xb") as dest:
                            rollback.callback(path.unlink, missing_ok=True)
                            dest.write(payload)
                    store_frames(db, name, fingerprint(cache.music / name), mouth)
        # Publish the playlist last. A failed save leaves only unreachable
        # cache rows, discarded by the next ordinary LipSync.sync().
        if cache.data_file.read_bytes() != source:
            raise RuntimeError("Playlist changed during import. Stop all writers and retry.")
        data(cache.data_file).save(config)
        rollback.pop_all()
    return actions


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--assets", type=Path, required=True, help="Old public/assets/performances directory")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    load_env_file(os.environ.get("SLEEPY_ENV_FILE") or None)
    paths = Paths.from_env()
    print("Apply" if args.apply else "Preview", paths.data_file, paths.music)
    changes = migrate(LipSync(paths.music, paths.data_file), args.assets, apply=args.apply)
    print("\n".join(changes) or "Nothing to import.")
