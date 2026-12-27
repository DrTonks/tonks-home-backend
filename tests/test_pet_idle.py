from contextlib import ExitStack
from datetime import datetime
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from sleepy_app.app import create_app

LINES = {'static': '它把思念藏进了旋律里。', 'live2d': '这段旋律听起来很适合哼唱呢！',
         'nichika': '这段旋律有点难唱，反倒让人想试试。'}


class IdleTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        directory = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, {
            'SLEEPY_DATA_DIR': directory, 'SLEEPY_ENV_FILE': directory + '/missing',
            'SLEEPY_ADMIN_SECRET': 'test-only',
        }, clear=True))
        self.day = stack.enter_context(patch('sleepy_app.personal.diary.today', return_value='2026-12-12'))
        app = create_app()
        self.client = app.test_client()
        self.store = app.extensions['sleepy_runtime'].recommendation_store
        self.ai = app.extensions['pet_ai_service'] = Mock()
        self.ai.search.search.return_value = [{'title': '小半', 'snippet': '一首歌'}]
        self.ai.provider.chat.return_value = {'content': json.dumps(LINES)}

    def add(self, title='小半', time='2026-12-09T16:00:00+00:00'):
        return self.store.create('music', title, '某访客', '某城市', now=datetime.fromisoformat(time))

    def index(self):
        return self.client.get('/pet/idle').get_json()

    def test_dates_title_filter_and_privacy(self):
        self.day.return_value = '2026-12-11'
        self.client.post('/diary/2026-12-11', json={'content': '私密正文', 'revision': 0},
                         headers={'X-Admin-Secret': 'test-only'})
        self.assertFalse(self.index()['diary'])
        self.day.return_value = '2026-12-12'
        self.add('昨天以前', '2026-12-09T15:59:59+00:00')
        self.add('https://example.org')
        self.add('联系我123456')
        self.add()
        self.add('《小半》')
        data = self.index()
        self.assertTrue(data['diary'])
        self.assertEqual(len(data['topics']), 1)
        self.assertNotIn('私密正文', str(data))
        self.assertNotIn('某访客', str(data))
        self.assertNotIn('小半', str(data))
        self.ai.search.search.assert_not_called()
        self.day.return_value = '2026-12-13'
        self.assertEqual(self.index(), {'day': '2026-12-13', 'diary': False, 'topics': []})

    def test_recommendation_cues_keep_only_nichika_stickers(self):
        base = {'emotion': 'curious', 'intensity': 1}
        for i, sticker in enumerate(('n_curious', 'quiet_angry', 'https://example.org', [], None), 1):
            with self.subTest(sticker=sticker):
                title = f'示例曲目{i}'
                row = self.add(title=title)
                path = '/pet/idle/' + self.index()['topics'][0]
                cue = {**base, 'emoji_id': sticker} if sticker is not None else base
                payload = {**LINES, 'cues': {'nichika': cue}}
                self.ai.provider.chat.return_value = {'content': json.dumps(payload)}
                expected = cue if sticker == 'n_curious' else base
                for _ in range(2):
                    self.assertEqual(self.client.post(path).json, {
                        'title': title, 'lines': LINES, 'cues': {'nichika': expected},
                    })
                self.assertEqual(self.ai.provider.chat.call_count, i)
                self.assertEqual(self.ai.search.search.call_count, i)
                self.store.delete(row['id'])

    def test_recommendation_change_anchors_in_its_line_and_shares_one_generation(self):
        self.add()
        path = '/pet/idle/' + self.index()['topics'][0]
        cue = {'emotion': 'curious', 'intensity': 1, 'changes': [
            {'after': '有点难唱，', 'emotion': 'happy', 'intensity': 1},
        ]}
        self.ai.config.shared_output_tokens = 160
        self.ai.provider.chat.return_value = {'content': json.dumps({**LINES, 'cues': {'nichika': cue}})}
        for _ in range(2):
            self.assertEqual(self.client.post(path).json, {
                'title': '小半', 'lines': LINES, 'cues': {'nichika': cue},
            })
        self.ai.provider.chat.assert_called_once()
        self.ai.search.search.assert_called_once()
        self.assertEqual(self.ai.provider.chat.call_args.kwargs['max_tokens'], 160)
        self.assertIn('changes', self.ai.provider.chat.call_args.args[0][0]['content'])

    def test_existing_pair_does_not_trigger_an_extra_search_or_chat(self):
        self.add()
        path = '/pet/idle/' + self.index()['topics'][0]
        self.assertEqual(self.client.post(path).status_code, 200)
        previous = {k: LINES[k] for k in ('static', 'live2d')}
        with self.store._connect() as db:
            db.execute('UPDATE pet_idle_cache SET lines=?', (json.dumps(previous),))
        self.assertEqual(self.client.post(path).json['lines'], previous)
        self.ai.search.search.assert_called_once()
        self.ai.provider.chat.assert_called_once()

    def test_missing_unsafe_or_duplicate_third_voice_keeps_and_caches_pair(self):
        pair = {k: LINES[k] for k in ('static', 'live2d')}
        cases = [{}, {'nichika': []}, {'nichika': '<script>'}, {'nichika': '账号请私信我。'},
                 {'nichika': LINES['static']}, {'nichika': '七草日花：' + LINES['live2d']}]
        for i, extra in enumerate(cases, 1):
            with self.subTest(extra=extra):
                row = self.add(title=f'示例曲目{i}')
                path = '/pet/idle/' + self.index()['topics'][0]
                self.ai.provider.chat.return_value = {'content': json.dumps({**pair, **extra})}
                for _ in range(2):
                    self.assertEqual(self.client.post(path).json['lines'], pair)
                self.assertEqual(self.ai.provider.chat.call_count, i)
                self.assertEqual(self.ai.search.search.call_count, i)
                self.store.delete(row['id'])

    def test_invalid_original_voice_still_fails_and_backs_off(self):
        self.add()
        path = '/pet/idle/' + self.index()['topics'][0]
        self.ai.provider.chat.return_value = {'content': json.dumps({**LINES, 'static': '<script>'})}
        self.assertEqual(self.client.post(path).status_code, 204)
        self.assertEqual(self.client.post(path).status_code, 204)
        self.ai.provider.chat.assert_called_once()
        self.ai.search.search.assert_called_once()

    def test_one_search_three_voices_and_deletion(self):
        row = self.add()
        path = '/pet/idle/' + self.index()['topics'][0]
        self.assertEqual(self.client.post('/pet/idle/' + 'f' * 24).status_code, 404)
        self.assertEqual(self.client.post(path, json={'query': 'wrong'}).json['lines'], LINES)
        self.assertEqual(self.client.post(path).json['title'], '小半')
        self.ai.search.search.assert_called_once_with('小半 歌曲')
        self.ai.provider.chat.assert_called_once()
        self.assertNotIn('某城市', str(self.ai.provider.chat.call_args))
        self.store.delete(row['id'])
        self.assertEqual(self.client.post(path).status_code, 404)

    def test_contention_and_search_failure_never_invent_a_reply(self):
        self.add()
        path = '/pet/idle/' + self.index()['topics'][0]
        inner = []
        def busy(_):
            inner.append(self.client.post(path).status_code)
            return []
        self.ai.search.search.side_effect = busy
        self.assertEqual(self.client.post(path).status_code, 204)
        self.assertEqual(inner, [204])
        self.assertEqual(self.index()['topics'], [])
        self.assertEqual(self.client.post(path).status_code, 204)
        self.ai.search.search.assert_called_once()
        self.ai.provider.chat.assert_not_called()

    def test_disabled_search_and_malformed_replies(self):
        self.add()
        path = '/pet/idle/' + self.index()['topics'][0]
        self.ai.search.available = False
        self.assertEqual(self.client.post(path).status_code, 204)
        self.ai.search.search.assert_not_called()
        self.ai.search.available = True
        self.ai.provider.chat.return_value = {'content': 'invalid'}
        self.assertEqual(self.client.post(path).status_code, 204)
