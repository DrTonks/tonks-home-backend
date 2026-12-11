from contextlib import ExitStack
import os
import tempfile
import unittest
from unittest.mock import patch

from sleepy_app.app import create_app


class DiaryTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, {
            'SLEEPY_DATA_DIR': directory, 'SLEEPY_ENV_FILE': directory + '/missing',
            'SLEEPY_ADMIN_SECRET': 'test-only',
        }, clear=True))
        self.directory = directory
        self.clock = stack.enter_context(patch('sleepy_app.personal.diary.today', return_value='2026-12-01'))
        self.client = create_app().test_client()

    def save(self, day, text, revision):
        return self.client.post('/diary/' + day, json={'content': text, 'revision': revision},
                                headers={'X-Admin-Secret': 'test-only'})

    def test_public_index_creates_missing_database_directory(self):
        path = os.path.join(self.directory, 'nested', 'community.sqlite3')
        with patch.dict(os.environ, {'SLEEPY_COMMUNITY_DB': path}):
            response = create_app().test_client().get('/diary')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json['dates'], [])
        self.assertTrue(os.path.isfile(path))

    def test_public_reading_and_admin_writes(self):
        self.assertEqual(self.client.get('/diary').json['dates'], [])
        self.assertEqual(self.client.post('/diary/2026-12-01', json={}).status_code, 403)
        self.assertEqual(self.save('2026-12-01', '第一页', 0).status_code, 201)
        self.assertEqual(self.save('2026-12-01', '重复', 0).status_code, 409)
        self.clock.return_value = '2026-12-11'
        self.assertEqual(self.save('2026-12-11', '第二页', 0).status_code, 201)
        self.assertEqual(self.save('2026-12-01', '改过的第一页', 1).json['revision'], 2)
        self.assertEqual(self.save('2026-12-01', '覆盖旧版本', 1).status_code, 409)
        book = create_app().test_client().get('/diary').json
        self.assertEqual(book['dates'], ['2026-12-11', '2026-12-01'])
        self.assertEqual(book['entry']['content'], '第二页')
        self.assertEqual(self.client.get('/diary/2026-12-01').json['content'], '改过的第一页')

    def test_invalid_pages_and_empty_dates(self):
        for day in ['20261201', '2026-02-30', '2026-12-02', '2026-11-30']:
            self.assertEqual(self.save(day, 'test', 0).status_code, 400)
        for content in [' ', 'a' * 2001]:
            self.assertEqual(self.save('2026-12-01', content, 0).status_code, 400)
        self.assertEqual(self.client.get('/diary/2026-11-30').status_code, 404)
        self.assertEqual(self.client.get('/diary').json['dates'], [])
