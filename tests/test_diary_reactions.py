from contextlib import ExitStack
import json
import os
import tempfile
import unittest
from unittest.mock import Mock, patch

from sleepy_app.app import create_app
from sleepy_app.personal import diary
from sleepy_app.personal.idle import parse_shared_lines, shared_fields
from pet_ai.rate_limit import RateLimitExceeded

LINES = {'static': '那段留白，倒是很有意思。', 'live2d': '今天的结尾有点可爱哦！',
         'nichika': '嘴上说着还好，写到结尾却藏不住开心呢。'}
DAY = '2026-12-12'


class DiaryReactionTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        folder = stack.enter_context(tempfile.TemporaryDirectory())
        stack.enter_context(patch.dict(os.environ, {
            'SLEEPY_DATA_DIR': folder, 'SLEEPY_ENV_FILE': folder + '/missing',
        }, clear=True))
        self.today = stack.enter_context(patch.object(diary, 'today', return_value=DAY))
        self.app = create_app()
        self.client = self.app.test_client()
        self.runtime = self.app.extensions['sleepy_runtime']
        self.ai = self.app.extensions['pet_ai_service'] = Mock()
        self.ai.provider.chat.return_value = {'content': json.dumps(LINES)}
        self.ai.search.search.return_value = [{'title': '示例', 'snippet': '公开内容'}]
        self.save(DAY, '看了电影《示例》，感觉很好。')

    def save(self, day, text):
        with diary.connect_diary(self.runtime) as db:
            db.execute('INSERT INTO diary_pages VALUES (?,?,1) ON CONFLICT(day) '
                       'DO UPDATE SET content=excluded.content,revision=revision+1', (day, text))

    def ask(self, day=DAY, revision=1, **extra):
        return self.client.post('/pet/diary/' + day, json={'revision': revision, **extra})

    def test_only_published_dates_and_current_revision(self):
        for day in ('invalid', '2026-12-13', '20261212'):
            self.assertEqual(self.ask(day).status_code, 400)
        self.assertEqual(self.ask('2026-12-11').status_code, 404)
        self.assertEqual(self.ask(revision=True).status_code, 400)
        self.assertEqual(self.ask(revision=2).status_code, 409)
        self.assertEqual(self.ask(content='编辑中的内容').status_code, 400)
        self.ai.provider.chat.assert_not_called()

    def test_bounded_history_search_and_shared_cache(self):
        for i in range(7, 12):
            self.save('2026-12-%02d' % i, '内容' + str(i) + '电影《旧作品》')
        self.save('2026-12-13', '后来的文章')
        first = self.ask()
        self.assertTrue(first.cache_control.no_store)
        self.assertEqual(first.json, {'lines': LINES})
        self.assertEqual(self.ask().json, first.json)
        self.ai.provider.chat.assert_called_once()
        self.ai.search.search.assert_called_once_with('示例 电影')
        self.ai.limiter.check_request.assert_called_once()
        messages = self.ai.provider.chat.call_args.args[0]
        data = json.loads(messages[1]['content'])
        self.assertEqual(len(data['earlier']), 3)
        self.assertIn('内容11', data['earlier'][0])
        self.assertNotIn('后来的文章', str(messages))
        self.assertNotIn('内容8', str(messages))
        self.save('2026-12-11', '修改')
        self.assertEqual(self.ask().status_code, 200)
        self.today.return_value = '2026-12-13'
        self.assertEqual(self.ask().status_code, 200)
        self.assertEqual(self.ai.provider.chat.call_count, 3)

    def test_nichika_cue_is_sanitized_and_cached_with_the_current_revision(self):
        cue = {'emotion': 'wry', 'intensity': 2, 'emoji_id': 'n_flat'}
        cues = {'nichika': {**cue, 'asset': 'https://example.org'}, 'static': cue}
        self.ai.provider.chat.return_value = {'content': json.dumps({**LINES, 'cues': cues})}
        for _ in range(2):
            self.assertEqual(self.ask().json, {'lines': LINES, 'cues': {'nichika': cue}})
        self.ai.provider.chat.assert_called_once()
        self.ai.search.search.assert_called_once()
        prompt = self.ai.provider.chat.call_args.args[0][0]['content']
        self.assertIn('n_flat', prompt)
        self.assertNotIn('quiet_angry', prompt)
        self.save(DAY, '换了一篇日记')
        self.ai.provider.chat.return_value = {'content': json.dumps(LINES)}
        self.assertEqual(self.ask(revision=2).json, {'lines': LINES})

    def test_two_turns_match_only_the_final_line_and_survive_cache_reads(self):
        lines = {**LINES, 'nichika': '怎么又练到这么晚。可这句确实好听，今天也辛苦啦。'}
        self.assertEqual(len(lines['nichika']), 24)
        first = {'after': '这么晚。', 'emotion': 'surprised', 'intensity': 1}
        last = {'after': '好听，', 'emotion': 'happy', 'intensity': 2}
        base = {'emotion': 'annoyed', 'intensity': 1, 'emoji_id': 'n_cheer'}
        cue = {**base, 'changes': [
            {**first, 'after': '这么晚？', 'asset': 'unsafe', 'emoji_id': 'n_angry'},
            {**last, 'ms': 123},
        ]}
        payload = {**lines, 'nichika': '日花：' + lines['nichika'].replace('。', '？', 1),
                   'cues': {'nichika': cue}}
        self.ai.config.shared_output_tokens = 320
        self.ai.provider.chat.return_value = {'content': json.dumps(payload)}
        expected = {'lines': lines, 'cues': {'nichika': {**base, 'changes': [first, last]}}}
        self.assertEqual(self.ask().json, expected)
        self.assertEqual(self.ask().json, expected)
        self.ai.provider.chat.assert_called_once()
        self.assertEqual(self.ai.provider.chat.call_args.kwargs['max_tokens'], 320)
        self.assertIn('changes', self.ai.provider.chat.call_args.args[0][0]['content'])

    def test_bad_changes_never_change_the_text_mood_or_sticker(self):
        base = {'emotion': 'wry', 'intensity': 1, 'emoji_id': 'n_flat'}
        first = {'after': '这么晚，', 'emotion': 'shy', 'intensity': 2}
        second = {'after': '好听，', 'emotion': 'happy', 'intensity': 1}

        def check(text, changes, keep=None):
            with self.subTest(text=text, changes=changes):
                lines = {**LINES, 'nichika': text}
                raw = {**lines, 'cues': {'nichika': {**base, 'changes': changes}}}
                expected = {**base, **({'changes': keep} if keep else {})}
                self.assertEqual(parse_shared_lines(json.dumps(raw)), {**lines, 'cues': {'nichika': expected}})
                self.assertEqual(shared_fields(raw), {'lines': lines, 'cues': {'nichika': expected}})

        text = '怎么又练到这么晚，可这句确实好听，今天也辛苦啦。'
        for invalid in (True, {}, None, [first, second, first], ['shy'], [{'intensity': 1}],
                        [{**first, 'intensity': True}], [{**first, 'emotion': 'wry'}],
                        [{**first, 'emotion': []}], [{**first, 'emotion': 'invalid'}]):
            check(text, invalid)
        for after in (None, [], '', '。', '这么晚', ' 这么晚，', '不存在，', '辛苦啦。'):
            check(text, [{**first, 'after': after}])
        check('练到这么晚，原来还真能练到这么晚，真是坐不住呀。', [first])
        check('怎么又练到这么晚，欸好听，今天也辛苦啦。', [first, second], [first])
        check('这么晚，真不该再熬下去啦。', [first])
        check('怎么又练到这么晚，快睡吧。', [first])
        check('怎么又练到这么晚……今天也辛苦啦。', [{**first, 'after': '这么晚…'}])
        check('好' * 24 + '，今天也辛苦啦。', [{**first, 'after': '好' * 24 + '，'}])
        check(text, [second, first], [second])
        check(text, [first, {**second, 'after': text[:-7]}], [first])
        check(text, [first, {**second, 'emotion': 'shy'}], [first])
        check(text, [None, second], [second])
        check('又练到这么晚，可这句确实好听，今天也辛苦啦。', [first, second], [first])

    def test_invalid_cues_preserve_all_safe_lines(self):
        cases = [None, [], {'nichika': 'sad'}, {'nichika': {'emotion': [], 'intensity': 2}},
                 {'nichika': {'emotion': 'unknown', 'intensity': 1}},
                 *({'nichika': {'emotion': 'shy', 'intensity': value}}
                   for value in (None, 0, 3, 1.0, True, '2', []))]
        for i, cues in enumerate(cases, 1):
            with self.subTest(cues=cues):
                day = f'2026-11-{i:02d}'
                self.save(day, '今天随手写了一段。')
                self.ai.provider.chat.return_value = {'content': json.dumps({**LINES, 'cues': cues})}
                self.assertEqual(self.ask(day).json, {'lines': LINES})
                self.assertEqual(self.ask(day).json, {'lines': LINES})
                self.assertEqual(self.ai.provider.chat.call_count, i)

    def test_existing_pair_expires_normally_without_extra_generation(self):
        self.assertEqual(self.ask().status_code, 200)
        previous = {k: LINES[k] for k in ('static', 'live2d')}
        with diary.connect_diary(self.runtime) as db:
            db.execute('UPDATE diary_reactions SET lines=?', (json.dumps(previous),))
        self.assertEqual(self.ask().json['lines'], previous)
        self.ai.provider.chat.assert_called_once()

    def test_missing_unsafe_or_duplicate_third_voice_keeps_and_caches_pair(self):
        pair = {k: LINES[k] for k in ('static', 'live2d')}
        cases = [{}, {'nichika': None}, {'nichika': '联系方式请找我。'},
                 {'nichika': '对方说了 1 2 3 4 5 6。'}, {'nichika': '日花：' + LINES['static']},
                 {'nichika': LINES['live2d']}]
        for i, extra in enumerate(cases, 1):
            with self.subTest(extra=extra):
                day = f'2026-12-{i:02d}'
                self.save(day, '看了电影《示例》。')
                cues = {'nichika': {'emotion': 'curious', 'intensity': 1}}
                self.ai.provider.chat.return_value = {'content': json.dumps({**pair, **extra, 'cues': cues})}
                for _ in range(2):
                    self.assertEqual(self.ask(day).json, {'lines': pair})
                self.assertEqual(self.ai.provider.chat.call_count, i)
                self.assertEqual(self.ai.search.search.call_count, i)

    def test_duplicate_original_voices_still_fail_and_back_off(self):
        self.ai.provider.chat.return_value = {'content': json.dumps({**LINES, 'live2d': LINES['static']})}
        self.assertEqual(self.ask().status_code, 204)
        self.assertEqual(self.ask().status_code, 204)
        self.ai.provider.chat.assert_called_once()

    def test_pending_generation_and_stale_write(self):
        def delayed(*args, **kwargs):
            self.assertEqual(self.ask().status_code, 202)
            self.save(DAY, '修改过的日记')
            return {'content': json.dumps(LINES)}
        self.ai.provider.chat.side_effect = delayed
        self.assertEqual(self.ask().status_code, 204)
        self.assertEqual(self.ask().status_code, 409)
        self.ai.provider.chat.side_effect = None
        self.assertEqual(self.ask(revision=2).status_code, 200)
        self.assertEqual(self.ai.provider.chat.call_count, 2)

    def test_waiter_from_yesterday_cannot_replace_todays_result(self):
        tomorrow = '2026-12-13'
        self.today.return_value = tomorrow
        self.assertEqual(self.ask().status_code, 200)
        self.today.side_effect = [DAY, tomorrow]
        self.assertEqual(self.ask().status_code, 204)
        self.today.side_effect = None
        self.assertEqual(self.ask().json, {'lines': LINES})
        self.ai.provider.chat.assert_called_once()

    def test_midnight_during_generation(self):
        def delayed(*args, **kwargs):
            self.today.return_value = '2026-12-13'
            return {'content': json.dumps(LINES)}
        self.ai.provider.chat.side_effect = delayed
        self.assertEqual(self.ask().status_code, 204)

    def test_quiet_failure_and_retry_backoff(self):
        self.ai.provider.chat.return_value = {'content': '{"static":"<script>","live2d":"bad"}'}
        for _ in range(2):
            self.assertEqual(self.ask().status_code, 204)
        self.ai.provider.chat.assert_called_once()

    def test_search_failure_and_private_titles(self):
        self.ai.search.search.side_effect = RuntimeError()
        self.assertEqual(self.ask().status_code, 200)
        for i, text in enumerate(('私人记录', '电影《电话123456》', '电影《https://abc》', '电影《ｗｗｗ示例》'), 2):
            self.save(DAY, text)
            self.assertEqual(self.ask(revision=i).status_code, 200)
        self.ai.search.search.assert_called_once()

    def test_daily_limit_and_disabled(self):
        os.environ['SLEEPY_DIARY_AI_DAILY_LIMIT'] = '0'
        self.assertEqual(self.ask().status_code, 204)
        os.environ['SLEEPY_DIARY_AI_DAILY_LIMIT'] = '1'
        self.ai.limiter.check_request.side_effect = RateLimitExceeded()
        self.assertEqual(self.ask().status_code, 429)
        self.ai.limiter.check_request.side_effect = None
        self.assertEqual(self.ask().status_code, 200)
        self.assertEqual(self.ask().status_code, 200)
        self.save(DAY, '日记修改')
        self.assertEqual(self.ask(revision=2).status_code, 429)
        self.ai.provider.chat.assert_called_once()
