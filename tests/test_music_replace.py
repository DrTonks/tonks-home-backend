"""A replacement never removes the last good copy before the playlist commit."""
from concurrent.futures import ThreadPoolExecutor
from importlib.util import find_spec
from io import BytesIO
import os
from pathlib import Path
import subprocess
import tempfile
import threading
import unittest
from unittest.mock import patch

from sleepy_app.app import create_app
from sleepy_app.config import Paths
from sleepy_app.media import lipsync

ADMIN = {'X-Admin-Secret': 'replace-test'}
API = '/music/replace'


class ReplaceMusicTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        env = patch.dict(os.environ, {'SLEEPY_DATA_DIR': tmp.name, 'SLEEPY_ADMIN_SECRET': 'replace-test',
                                      'SLEEPY_ENV_FILE': str(Path(tmp.name) / 'absent.env')}, clear=True)
        env.start()
        self.addCleanup(env.stop)
        paths = Paths.from_env()
        paths.data_file.write_text('{"music_files":[]}', encoding='utf-8')
        self.app = create_app(paths)
        self.client = self.app.test_client()
        self.runtime = self.app.extensions['sleepy_runtime']
        self.media = self.runtime.media_service
        self.cache = self.media.lipsync
        self.group = self.add('Original')
        self.child = self.add('Singer B', self.group)
        self.sibling = self.add('Singer C', self.group)
        self.other = self.add('Other')
        self.cache.wake.clear()
        self.decode = patch.object(self.media, '_validate_replacement', return_value=True)
        self.validator = self.decode.start()
        self.addCleanup(self.decode.stop)

    def add(self, artist, group=''):
        data = {'file': (BytesIO(artist.encode()), 'song.mp3'), 'artist': artist, 'versionOf': group,
                'title': 'Song', 'isAiCover': 'true' if group else 'false',
                'lyrics': (BytesIO(b'[00:00]first'), 'song.lrc'),
                'cover': (BytesIO(artist.encode()), 'picture.png')}
        return self.client.post('/music/upload', headers=ADMIN, data=data).get_json()['file']['filename']

    def replace(self, name, group, payload=b'new', **extra):
        data = {'filename': name, 'groupFilename': group, 'file': (BytesIO(payload), '新版.MP3'), **extra}
        with self.app.test_client() as client:
            return client.post(API, headers=ADMIN, data=data).get_json()

    def snapshot(self):
        return {p.name: p.read_bytes() for p in self.cache.music.iterdir() if p.is_file()}

    def test_replacing_child_keeps_current_timeline_art_and_metadata(self):
        precise = b'[tonks-srt:1]\n[00:00.000]first\n[00:01.000]'
        with patch.object(lipsync, 'generate', return_value=bytes(24)):
            self.assertEqual(self.cache.sync(), 0)
            with patch.object(self.media.calibration, 'read', return_value=('v', precise, bytes(24))):
                response = self.replace(self.child, self.group)
            self.assertTrue(response['success'])
            self.assertEqual(response['replaced'], self.child)
            name = response['filename']
            self.assertNotEqual(name, self.child)
            self.assertEqual(self.cache.names(), [self.other, self.group, name, self.sibling])
            self.assertFalse(any(f.startswith(self.child) for f in self.snapshot()))
            self.assertIsNone(self.cache.read(self.child))
            self.assertEqual(response['music'], self.client.get('/music/list').get_json()['music'])
            track = response['music'][2]
            self.assertEqual((track['title'], track['artist'], track['versionOf']), ('Song', 'Singer B', self.group))
            self.assertTrue(track['isAiCover'] and track['hasLyrics'] and track['hasCover'])
            self.assertFalse(track['hasLipSync'])
            self.assertNotIn('_calibrationSource', track)
            self.assertEqual(track['recordingId'], self.child)
            self.assertEqual((self.cache.music / name).read_bytes(), b'new')
            with self.client.get(track['coverUrl']) as art:
                self.assertEqual(art.get_data(), b'Singer B')
            with self.client.get('/music/lyrics/' + name) as text:
                self.assertEqual(text.get_data(), precise)
            self.assertTrue(self.cache.wake.is_set())
            self.assertEqual(self.cache.sync(), 0)
            self.assertEqual(self.cache.read(name)[1], bytes(24))
            jobs = self.media.calibration.dispatch({'action': 'list'})['jobs']
            self.assertIn((name, 'pending'), [(j['filename'], j['status']) for j in jobs])

    def test_replace_main_reparents_every_sibling_and_converts_srt(self):
        sub = (BytesIO(b'1\n00:00:01,000 --> 00:00:02,000\nhello'), 'new.srt')
        response = self.replace(self.group, self.group, lyrics=sub)
        main = response['filename']
        self.assertEqual(self.cache.names(), [self.other, main, self.child, self.sibling])
        self.assertEqual([r.get('versionOf') for r in response['music']], [None, None, main, main])
        self.assertFalse(response['music'][1]['isAiCover'])
        self.assertEqual((self.cache.music / (main + '.lrc')).read_bytes(),
                         b'[tonks-srt:1]\n[00:01.000]hello\n[00:02.000]')
        self.assertFalse(any(f.startswith(self.group) for f in self.snapshot()))
        self.assertEqual(self.replace(self.child, self.group)['code'], 'conflict')
        self.assertEqual(self.replace(self.group, self.group)['code'], 'conflict')
        replacement = self.replace(self.child, main)
        self.assertTrue(replacement['success'])
        latest = self.replace(replacement['filename'], main)
        self.assertEqual(latest['music'][2]['recordingId'], self.child)

    def test_auth_validation_and_failed_commit_leave_all_old_assets(self):
        files, names = self.snapshot(), self.cache.names()
        self.assertEqual(self.client.post(API).get_json()['code'], 'not authorized')
        self.assertFalse(self.client.post(API, headers=ADMIN, data={'filename': self.other}).get_json()['success'])
        for name in ('../bad', '..', r'..\name', [self.child, self.other]):
            self.assertEqual(self.replace(name, self.group)['code'], 'bad request')
        self.assertEqual(self.replace(self.child, self.group, lyrics=(BytesIO(b'wrong'), 'a.srt'))['code'],
                         'invalid lyrics')
        self.validator.assert_not_called()
        self.assertEqual(self.replace(self.child, self.other)['code'], 'conflict')
        self.validator.return_value = False
        self.assertEqual(self.replace(self.child, self.group)['code'], 'invalid audio')
        self.validator.return_value = True
        with patch.object(self.runtime.d, 'dset', side_effect=OSError('disk full')):
            self.assertEqual(self.replace(self.child, self.group)['code'], 'server error')
        self.assertFalse(self.cache.wake.is_set())
        self.assertEqual(self.snapshot(), files)
        self.assertEqual(self.cache.names(), names)

    def test_validation_does_not_lock_playlist_or_allow_a_stale_commit(self):
        ready = threading.Event()
        resume = threading.Event()

        def decode(path):
            if path.read_bytes() == b'first':
                ready.set()
                self.assertTrue(resume.wait(5))
            return True

        self.validator.side_effect = decode
        with ThreadPoolExecutor(max_workers=1) as executor:
            pending = executor.submit(self.replace, self.other, self.other, b'first')
            self.assertTrue(ready.wait(5))
            try:
                winner = self.replace(self.other, self.other, b'second')
            finally:
                resume.set()
            self.assertEqual(pending.result()['code'], 'conflict')
        self.assertEqual(self.cache.names()[0], winner['filename'])
        self.assertEqual((self.cache.music / winner['filename']).read_bytes(), b'second')
        self.assertNotIn(b'first', self.snapshot().values())

    @unittest.skipUnless(find_spec('imageio_ffmpeg'), 'install requirements-lipsync.txt for codec checks')
    def test_real_decoding_rejects_corrupt_mp3_before_publication(self):
        import imageio_ffmpeg
        self.decode.stop()
        files = self.snapshot()
        for payload in (b'', b'ID3' + bytes(1000)):
            self.assertEqual(self.replace(self.other, self.other, payload)['code'], 'invalid audio')
            self.assertEqual(self.snapshot(), files)
        payload = subprocess.check_output([imageio_ffmpeg.get_ffmpeg_exe(), '-v', 'error',
                                           '-f', 'lavfi', '-i', 'sine=duration=0.4', '-f', 'mp3', '-'],
                                          timeout=10)
        self.assertTrue(self.replace(self.other, self.other, payload)['success'])
