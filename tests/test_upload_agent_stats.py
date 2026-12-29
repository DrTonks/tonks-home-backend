import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from clients import upload_agent_stats as stats


DAY = '2026-10-01'


def record(kind, payload, timestamp=DAY + 'T09:00:00.000Z'):
    return {'timestamp': timestamp, 'type': kind, 'payload': payload}


def meta(session_id='session-a', **kwargs):
    return record('session_meta', {'id': session_id, **kwargs})


def message(role, text, **kwargs):
    return record('response_item', {
        'type': 'message', 'role': role,
        'content': [{'type': 'input_text' if role == 'user' else 'output_text', 'text': text}],
        **kwargs,
    })


def event(role, text):
    return record('event_msg', {'type': 'user_message' if role == 'user' else 'agent_message', 'message': text})


def tool(call_id='call-1', kind='function_call'):
    return record('response_item', {'type': kind, 'call_id': call_id, 'name': 'test', 'arguments': '{}'})


class AgentActivityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name).resolve()  # Match real paths returned by discovery on macOS.

    def log(self, name, entries):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('\n'.join(json.dumps(e) for e in entries) + '\n', encoding='utf8')
        return str(path)

    def test_new_desktop_messages_without_legacy_events(self):
        path = self.log('new.jsonl', [
            meta(), message('user', 'question', id='u1'),
            message('assistant', 'progress', phase='commentary', id='a1'),
            message('assistant', 'answer', phase='final_answer', id='a2'),
            tool(), tool('call-2', 'custom_tool_call'),
            record('response_item', {'type': 'function_call_output', 'call_id': 'call-1', 'output': 'ok'}),
        ])
        self.assertEqual(stats.process_codex_session_file(path)[DAY], {
            'msg': 3, 'tool': 2, 'sids': {'session-a'},
        })

    def test_context_reasoning_and_guardian_are_not_visible_messages(self):
        path = self.log('context.jsonl', [
            meta(), message('developer', 'instructions'),
            message('user', '<environment_context>context</environment_context>'),
            message('user', 'setup', internal_chat_message_metadata_passthrough={
                'content_item_kinds': ['environments.environment_context']}),
            message('assistant', 'reasoning', channel='analysis'),
            message('assistant', 'summary', phase='summary'),
            meta('background', thread_source='guardian_review'),
            message('user', 'review request'), message('assistant', 'review result'), tool(),
            meta('session-a'), message('user', 'real question'),
        ])
        self.assertEqual(stats.process_codex_session_file(path)[DAY], {
            'msg': 1, 'tool': 0, 'sids': {'session-a'},
        })

    def test_legacy_and_response_mirrors_are_not_added_twice(self):
        path = self.log('legacy.jsonl', [
            meta(), event('user', 'hello'), message('user', 'hello'),
            event('assistant', 'answer'), message('assistant', 'answer'),
            event('user', 'hello'), message('user', 'hello'),
            # A format switch within the same session/day still counts new messages.
            message('user', 'new-format-only'), event('assistant', 'legacy-only'),
        ])
        self.assertEqual(stats.process_codex_session_file(path)[DAY]['msg'], 5)

    def test_archived_copies_and_resume_segments_are_deduplicated(self):
        initial = [meta(), message('user', 'question', id='m1'), tool()]
        paths = [
            self.log('sessions/first.jsonl', initial),
            self.log('archived_sessions/copy.jsonl', initial),
            self.log('sessions/resumed.jsonl', initial + [message('assistant', 'answer', id='m2'), tool('call-2')]),
            self.log('sessions/other.jsonl', [meta('session-b'), message('user', 'question', id='m1')]),
        ]
        self.assertEqual(stats.process_codex_session_files(paths)[DAY], {
            'msg': 3, 'tool': 2, 'sids': {'session-a', 'session-b'},
        })

    def test_same_prompt_after_format_switch_is_not_lost(self):
        later = message('user', 'continue')
        later['timestamp'] = DAY + 'T10:00:00Z'
        path = self.log('switch.jsonl', [meta(), event('user', 'continue'), later])
        self.assertEqual(stats.process_codex_session_file(path)[DAY]['msg'], 2)

    def test_mirrors_with_different_timestamps_match_once(self):
        response = message('assistant', 'answer')
        response['timestamp'] = DAY + 'T09:00:00.200Z'
        path = self.log('mirrors.jsonl', [meta(), event('assistant', 'answer'), response])
        self.assertEqual(stats.process_codex_session_file(path)[DAY]['msg'], 1)

    def test_no_id_copy_number_is_per_session_within_a_rollout(self):
        same = message('user', 'same content and time')
        one = self.log('first.jsonl', [meta('a'), same, meta('b'), same])
        two = self.log('second.jsonl', [meta('b'), same])
        self.assertEqual(stats.process_codex_session_files([one, two])[DAY]['msg'], 2)
        self.assertEqual(self.scan([one, two]), [
            {'date': DAY, 'messageCount': 2, 'sessionCount': 2, 'toolCallCount': 0},
        ])

    def test_no_id_copies_preserve_real_repeated_messages(self):
        entries = [meta(), event('user', 'again'), event('user', 'again'), tool()]
        paths = [self.log('a.jsonl', entries), self.log('b.jsonl', entries)]
        self.assertEqual(stats.process_codex_session_files(paths)[DAY]['msg'], 2)

    def test_image_only_user_message_counts(self):
        path = self.log('image.jsonl', [meta(), record('response_item', {
            'type': 'message', 'role': 'user', 'content': [{'type': 'input_image', 'image_url': 'local-image'}],
        })])
        self.assertEqual(stats.process_codex_session_file(path)[DAY]['msg'], 1)

    def test_malformed_lines_do_not_abort_remaining_records(self):
        path = self.log('bad.jsonl', [None, [], {}, record('response_item', None),
            record('event_msg', {}, timestamp=3),
            record('event_msg', {'type': 'user_message', 'message': 'bad-date'}, timestamp='2026-99-99'),
            meta(), message('user', 'valid'),
        ])
        with open(path, 'a', encoding='utf8') as f:
            f.write('{incomplete\n' + json.dumps(message('assistant', 'still valid')) + '\n')
        self.assertEqual(stats.process_codex_session_file(path)[DAY]['msg'], 2)

    def test_pathological_json_is_skipped_per_line_by_both_readers(self):
        bad = '9' * 4301 + '\n' + '[' * 3000 + ']' * 3000 + '\n'
        claude = self.log('claude.jsonl', [{'type': 'user', 'timestamp': DAY + 'T09:00:00Z'}])
        codex = self.log('codex.jsonl', [meta(), message('user', 'hi')])
        for path in (Path(claude), Path(codex)):
            path.write_text(bad + path.read_text(encoding='utf8'), encoding='utf8')
        self.assertEqual(stats.process_session_file(claude, False, 'claude')[DAY]['msg'], 1)
        self.assertEqual(stats.process_codex_session_file(codex)[DAY]['msg'], 1)

    def test_custom_home_active_and_archive_discovery(self):
        active = self.log('custom/sessions/2026/active.jsonl', [])
        archived = self.log('custom/archived_sessions/old.jsonl', [])
        with patch.dict(os.environ, {'CODEX_HOME': str(self.root / 'custom')}):
            self.assertEqual(set(stats.find_codex_session_files()), {active, archived})

    def test_archive_without_active_directory_is_scanned(self):
        archived = self.log('custom/archived_sessions/only.jsonl', [])
        with patch.dict(os.environ, {'CODEX_HOME': str(self.root / 'custom')}):
            self.assertEqual(stats.find_codex_session_files(), [archived])

    def test_claude_and_codex_counts_remain_separate(self):
        claude = self.log('claude.jsonl', [
            {'type': 'user', 'timestamp': DAY + 'T09:00:00Z'},
            {'type': 'assistant', 'timestamp': DAY + 'T09:00:01Z', 'message': {'content': [{'type': 'tool_use'}]}},
        ])
        codex = self.log('codex.jsonl', [meta('same-id'), message('user', 'hi'), tool()])
        with patch.object(stats, 'find_session_files', return_value=[(claude, False, 'same-id')]), \
             patch.object(stats, 'find_codex_session_files', return_value=[codex]), contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(stats.compute_daily_activity(), [{
                'date': DAY, 'messageCount': 3, 'sessionCount': 2, 'toolCallCount': 2,
            }])

    def test_cache_merge_is_monotonic_and_preview_does_not_write(self):
        cache_path = self.root / 'stats-cache.json'
        original = {'version': 7, 'unrelated': {'keep': True}, 'dailyActivity': [{
            'date': DAY, 'messageCount': 0, 'sessionCount': 5, 'toolCallCount': 20,
        }]}
        cache_path.write_text(json.dumps(original), encoding='utf8')
        original_bytes = cache_path.read_bytes()
        new = [{'date': DAY, 'messageCount': 10, 'sessionCount': 3, 'toolCallCount': 2}]
        with patch.object(stats, 'compute_daily_activity', return_value=new), contextlib.redirect_stdout(io.StringIO()):
            preview = stats.update_stats_cache(str(cache_path), write=False)
            self.assertEqual(cache_path.read_bytes(), original_bytes)
            actual = stats.update_stats_cache(str(cache_path))
        self.assertEqual(actual, preview)
        self.assertEqual(actual[0], {'date': DAY, 'messageCount': 10, 'sessionCount': 5, 'toolCallCount': 20})
        self.assertEqual(json.loads(cache_path.read_text())['unrelated'], {'keep': True})

    def scan(self, codex, claude=(), **options):
        with patch.object(stats, 'find_session_files', return_value=claude), \
             patch.object(stats, 'find_codex_session_files', return_value=codex), \
             contextlib.redirect_stdout(io.StringIO()):
            return stats.update_stats_cache(self.root / 'stats.json', **options)

    def test_warm_index_reads_no_logs_and_keeps_only_opaque_keys_and_totals(self):
        one = self.log('a.jsonl', [meta('private-id'), message('user', 'private body')])
        two = self.log('b.jsonl', [{'type': 'user', 'timestamp': DAY + 'T09:00:00Z'},
                                   {'type': 'user', 'timestamp': 'not-a-date'}])
        claude = [(two, False, 'private-claude-id')]
        initial = self.scan([one], claude)
        self.assertEqual(len(initial), 1)
        self.assertEqual(initial[0]['messageCount'], 2)
        index = (self.root / 'stats.json.sleepy-index').read_text()
        for private in ['private-id', 'private-claude-id', 'private body', 'a.jsonl',
                        stats._fingerprint('private body').hex()]:
            self.assertNotIn(private, index)
        with patch.object(stats, '_codex_records', side_effect=AssertionError), \
             patch.object(stats, 'process_session_file', side_effect=AssertionError):
            self.assertEqual(self.scan([one], claude), initial)

    def test_incremental_and_full_counts_match_with_mixed_sessions_and_new_mirrors(self):
        first = self.log('first.jsonl', [meta(), message('user', 'question'), tool(),
                                        meta('other'), message('assistant', 'other')])
        untouched = self.log('untouched.jsonl', [meta('separate'), tool()])
        self.scan([first, untouched])
        mirror = self.log('mirror.jsonl', [meta(), event('user', 'question'), tool(), tool('new')])
        with patch.object(stats, '_codex_records', wraps=stats._codex_records) as parse:
            data = self.scan([first, mirror, untouched])
        self.assertCountEqual([call.args[0] for call in parse.call_args_list], [first, mirror])
        self.assertEqual(data, [{'date': DAY, 'messageCount': 2, 'toolCallCount': 3, 'sessionCount': 3}])
        with open(mirror, 'a', encoding='utf8') as f:
            f.write(json.dumps(message('assistant', 'answer')) + '\n')
        updated = self.scan([first, mirror, untouched])
        self.assertEqual(updated[0]['messageCount'], 3)
        self.assertEqual(updated, self.scan([first, mirror, untouched], rebuild=True))

    def test_truncation_archive_and_disappearing_duplicates_restore_group_membership(self):
        name = self.log('one.jsonl', [meta(), message('user', 'a')])
        dup = self.log('two.jsonl', [meta(), message('user', 'a'), message('assistant', 'b')])
        def compute(before):
            now = {}
            with contextlib.redirect_stdout(io.StringIO()):
                data = stats.compute_daily_activity(before, now)
            return data, now
        with patch.object(stats, 'find_session_files', return_value=[]), \
             patch.object(stats, 'find_codex_session_files') as paths:
            paths.return_value = [name, dup]
            original, index = compute({})
            self.assertEqual(original[0]['messageCount'], 2)
            paths.return_value = [name]
            removed, index = compute(index)
            self.assertEqual(removed[0]['messageCount'], 1)
            self.log('one.jsonl', [meta('other')])
            empty, _ = compute(index)
            self.assertEqual(empty, [])

    def test_broken_index_dry_run_and_rebuild(self):
        path = self.log('one.jsonl', [meta(), message('assistant', 'message')])
        self.scan([path], write=False)
        index = self.root / 'stats.json.sleepy-index'
        self.assertFalse(index.exists())
        self.assertFalse((self.root / 'stats.json').exists())
        self.scan([path])
        contents = json.loads(index.read_text())
        contents['index']['sessions'] = {}
        index.write_text(json.dumps(contents))
        with patch.object(stats, '_codex_records', wraps=stats._codex_records) as parse:
            self.scan([path])
            parse.assert_called_once_with(path)
            unchanged = index.read_bytes()
            self.scan([path], rebuild=True, write=False)
            self.assertEqual(parse.call_count, 2)
        self.assertEqual(index.read_bytes(), unchanged)

    def test_unreadable_log_is_not_cached_as_empty(self):
        locked = self.log('locked.jsonl', [meta(), message('user', 'one')])
        good = self.log('good.jsonl', [meta('other'), message('assistant', 'two')])
        read = stats._codex_records
        def interrupted(path):
            if path == locked:
                raise PermissionError
            return read(path)
        with patch.object(stats, '_codex_records', side_effect=interrupted):
            first = self.scan([locked, good])
        self.assertEqual(first[0]['messageCount'], 1)
        with patch.object(stats, '_codex_records', wraps=read) as parser:
            retried = self.scan([locked, good])
            parser.assert_called_once_with(locked)
        self.assertEqual(retried[0]['messageCount'], 2)

    def test_archive_and_restore_unchanged_rollout_do_not_parse_again(self):
        path = Path(self.log('sessions/day/rollout.jsonl', [meta(), message('user', 'one')]))
        if not path.stat().st_ino:
            self.skipTest('no stable file id')
        mirror = self.log('sessions/resumed.jsonl', [meta(), message('user', 'one'), tool()])
        old = self.scan([str(path), mirror])
        archive = self.root / 'archived_sessions' / path.name
        archive.parent.mkdir()
        with patch.object(stats, '_codex_records', side_effect=AssertionError):
            path.rename(archive)
            self.assertEqual(self.scan([mirror, str(archive)]), old)
            archive.rename(path)
            self.assertEqual(self.scan([str(path), mirror]), old)

    def test_new_and_just_modified_archives_retain_unsent_activity(self):
        path = Path(self.log('sessions/rollout.jsonl', [meta(), message('user', 'one')]))
        self.scan([str(path)])
        extra = self.log('archived_sessions/other.jsonl', [meta('other'), tool()])
        with path.open('a', encoding='utf-8') as f:
            f.write(json.dumps(message('assistant', 'last reply')) + '\n')
        archive = path.rename(self.root / 'archived_sessions' / path.name)
        rows = self.scan([str(archive), extra])
        self.assertEqual(rows[0]['messageCount'], 2)
        self.assertEqual(rows[0]['toolCallCount'], 1)
        with patch.object(stats, '_codex_records', side_effect=AssertionError):
            self.assertEqual(self.scan([str(archive), extra]), rows)

    def test_file_rollover_preserves_session_counts_and_existing_history(self):
        path = self.log('active.jsonl', [meta(), message('user', 'one')])
        first = self.scan([path])
        archive = self.root / 'archived.jsonl'
        Path(path).rename(archive)
        self.assertEqual(self.scan([str(archive)]), first)
        index = self.root / 'stats.json.sleepy-index'
        with self.assertRaises(ValueError):
            self.scan([str(archive)], index_path=self.root / 'stats.json')
        index.write_text('bad-json')
        self.assertEqual(self.scan([str(archive)]), first)

    def test_fast_skip_applies_only_to_known_unrelated_rollout_types(self):
        def raw(kind, payload):
            return json.dumps({'timestamp': DAY+'T00:00:00Z', 'ordinal': 10, 'type': kind,
                               'payload': {'type': payload}}, separators=(',', ':')).encode()
        for kind, payload in [('compacted', 'message'), ('event_msg', 'token_count'),
                              ('response_item', 'custom_tool_call_output')]:
            self.assertTrue(stats._SKIP_LOG.match(raw(kind, payload)))
        for kind, payload in [('session_meta', 'id'), ('event_msg', 'user_message'),
                              ('response_item', 'message'), ('response_item', 'custom_tool_call')]:
            self.assertIsNone(stats._SKIP_LOG.match(raw(kind, payload)))

    def test_upload_sends_aggregate_counts_and_header_auth(self):
        activity = [{'date': DAY, 'messageCount': 2, 'sessionCount': 1, 'toolCallCount': 3}]
        with patch.object(stats.urllib.request, 'urlopen') as request:
            request.return_value.__enter__.return_value.read.return_value = b'{"success": true}'
            extra = [{**activity[0], 'other': 'private'}, {'date': 'bad-day'},
                     {**activity[0], 'messageCount': 'private'}]
            result = stats.upload_stats('https://example.com/api/', 'test-secret', 'test-machine', extra)
        self.assertTrue(result['success'])
        req = request.call_args.args[0]
        self.assertEqual(req.full_url, 'https://example.com/api/agent-activity')
        self.assertEqual(req.get_header('X-admin-secret'), 'test-secret')
        self.assertEqual(json.loads(req.data), {'machineId': 'test-machine', 'dailyActivity': activity})

    def test_cli_dry_run_neither_writes_cache_nor_uploads(self):
        today = stats.datetime.now(stats.timezone.utc).strftime('%Y-%m-%d')
        with patch('sys.argv', ['upload_agent_stats.py', '--dry-run']), \
             patch.object(stats, 'compute_daily_activity', return_value=[{
                 'date': today, 'messageCount': 2, 'sessionCount': 1, 'toolCallCount': 1}]), \
             patch.object(stats, 'load_stats_cache', return_value=None), \
             patch.object(stats, 'save_stats_cache') as save, \
             patch.object(stats, 'upload_stats') as upload, contextlib.redirect_stdout(io.StringIO()):
            stats.main()
        save.assert_not_called()
        upload.assert_not_called()


if __name__ == '__main__':
    unittest.main()
