"""Refresh the server's ID/artist index after editing the front-end catalogue.

Run python scripts/sync_bundled_music.py [path/to/performance-catalogue.json]
and commit the resulting metadata with the server. Normal music uploads never
require this step. There are no audio files or externally supplied URLs here.
"""
import argparse
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / 'sleepy_app/media/bundled_music.json'


def project(catalogue):
    result = {}
    for original, versions in catalogue.items():
        artists = {}
        for version in versions:
            key = version['id']
            artist = version['artist'].strip()
            if (not re.fullmatch(r'[a-zA-Z0-9_-]{1,64}', key)
                    or not artist or key in artists):
                raise ValueError(f'Invalid performance {original}: {key}')
            artists[key] = artist
        if artists:
            result[original] = artists
    return json.dumps(result, indent=2, ensure_ascii=False, sort_keys=True) + '\n'


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('input', type=Path, nargs='?',
                        default=ROOT.parent / 'tonks-home/src/lib/performance-catalogue.json')
    parser.add_argument('--check', action='store_true')
    args = parser.parse_args()
    data = project(json.loads(args.input.read_text(encoding='utf-8')))
    if args.check:
        if data != OUTPUT.read_text(encoding='utf-8'):
            raise SystemExit('Catalogue changed. Refresh the bundled music index.')
    else:
        OUTPUT.write_text(data, encoding='utf-8')
