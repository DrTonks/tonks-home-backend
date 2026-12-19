from concurrent.futures import ThreadPoolExecutor
import hashlib
from threading import Event
import unittest
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from sleepy_app.community import remote_avatars as avatars
from sleepy_app.community.avatar_response import preview_url

EMAIL = 'foo+tag@example.org'
PHOTO = b'\x89PNG\r\n\x1a\npicture'
PROFILE = b'{"login":"Octocat","id":583231,"email":"foo+tag@example.org"}'
SEARCH = b'{"items":[{"login":"Octocat"}],"total_count":1,"incomplete_results":false}'


class AvatarLookupTests(unittest.TestCase):
    def setUp(self):
        avatars._CACHE.clear()
        avatars._BACKOFF.clear()
        self.addCleanup(avatars._CACHE.clear)
        fetch = patch.object(avatars, '_get')
        self.get = fetch.start()
        self.addCleanup(fetch.stop)

    def test_numeric_qq_wins_and_qq_alias_does_not_trigger_email_search(self):
        self.assertIn('q1.qlogo.cn', preview_url('123456@qq.com', 'https://github.com/octocat'))
        self.assertTrue(preview_url('alias@qq.com', '').startswith('data:image/svg+xml,'))
        self.assertTrue(preview_url(EMAIL, '', True).startswith('data:image/svg+xml,'))
        self.get.assert_not_called()

    def test_rejects_unrelated_and_malformed_github_urls(self):
        for url in ('https://example.org', 'https://github.com.invalid/abc', 'https://github.com@fake.com/foo',
                    'https://github.com/topics/python', 'https://github.com/orgs/Octocat',
                    'https://github.com/', 'https://github.com/%2e%2e', 'https://github.com/octocat/..',
                    'https://github.com/Octocat//repo', 'https://github.com/Octocat/repo%2Fname'):
            self.assertTrue(preview_url(EMAIL, url).startswith('data:image/svg+xml,'))
        self.get.assert_not_called()
        self.get.side_effect = [PROFILE, PHOTO]
        self.assertTrue(preview_url('other@example.com', 'https://www.GitHub.com/Octocat/?tab=repositories')
                        .startswith('data:image/png;base64,'))
        self.assertEqual([call.args[0] for call in self.get.call_args_list],
                         ['https://api.github.com/users/octocat', 'https://avatars.githubusercontent.com/u/583231?s=96'])

    def test_github_repo_and_profile_use_same_owner_and_cache_without_email_search(self):
        self.get.side_effect = [PROFILE, PHOTO]
        for path in ('Octocat/xinxian-fpga-guitar', 'octocat/Hello-World.git/', 'Octocat?tab=repositories'):
            photo = preview_url(EMAIL, 'https://github.com/' + path)
            self.assertTrue(photo.startswith('data:image/png;base64,'))
        self.assertEqual([call.args[0] for call in self.get.call_args_list],
                         ['https://api.github.com/users/octocat', 'https://avatars.githubusercontent.com/u/583231?s=96'])

    def test_gravatar_sends_only_sha256_and_caches_result(self):
        self.get.return_value = PHOTO
        for email in (EMAIL, '  FOO+Tag@EXAMPLE.ORG  '):
            self.assertTrue(preview_url(email, '').startswith('data:image/png;base64,'))
        self.get.assert_called_once()
        digest = hashlib.sha256(EMAIL.encode()).hexdigest()
        self.assertEqual(self.get.call_args.args[0], f'https://gravatar.com/avatar/{digest}?s=96&d=404')
        self.assertNotIn(EMAIL, repr(avatars._CACHE))

    def test_absent_gravatar_searches_exact_public_email(self):
        self.get.side_effect = [None, SEARCH, PROFILE, PHOTO]
        self.assertTrue(preview_url(EMAIL, '').startswith('data:image/png;base64,'))
        url = urlsplit(self.get.call_args_list[1].args[0])
        self.assertEqual(url.netloc, 'api.github.com')
        self.assertEqual(parse_qs(url.query)['q'], [f'"{EMAIL}" in:email type:user'])

    def test_mismatch_ambiguous_and_negative_results_stay_local(self):
        for responses in ([None, SEARCH, PROFILE.replace(b'foo', b'bar')],
                          [None, SEARCH.replace(b'false', b'true')],
                          [None, SEARCH.replace(b'count":1', b'count":2')],
                          [None, b'{}'], [None, SEARCH, b'{"login":"Octocat","id":1,"email":null}']):
            avatars._CACHE.clear()
            self.get.reset_mock()
            self.get.side_effect = responses
            for _ in range(2):
                self.assertTrue(preview_url(EMAIL, '').startswith('data:image/svg+xml,'))
            self.assertEqual(self.get.call_count, len(responses))

    def test_transient_errors_or_bad_content_never_trigger_full_email_search(self):
        for failure in (TimeoutError(), OSError(), b'<html>no photo</html>'):
            self.get.reset_mock()
            self.get.side_effect = [failure]
            avatars._CACHE.clear()
            self.assertTrue(preview_url(EMAIL, '').startswith('data:image/svg+xml,'))
            self.get.assert_called_once()

    def test_duplicate_requests_also_obey_worker_limit(self):
        key = hashlib.sha256(EMAIL.encode()).hexdigest()
        with patch.dict(avatars._PENDING, {key: Event()}), patch.object(avatars, '_SLOTS') as slots:
            slots.acquire.return_value = False
            self.assertTrue(preview_url(EMAIL, '').startswith('data:image/svg+xml,'))
            slots.acquire.assert_called_once_with(blocking=False)
            slots.release.assert_not_called()
            self.get.assert_not_called()

    def test_wait_timeout_does_not_reuse_expired_avatar(self):
        key = hashlib.sha256(EMAIL.encode()).hexdigest()
        avatars._CACHE[key] = (0, ('image/png', PHOTO))
        pending = Event()
        with patch.dict(avatars._PENDING, {key: pending}), patch.object(pending, 'wait', return_value=False):
            self.assertTrue(preview_url(EMAIL, '').startswith('data:image/svg+xml,'))
            self.get.assert_not_called()

    def test_simultaneous_lookups_coalesce(self):
        entered, release = Event(), Event()
        def delayed(*_):
            entered.set()
            release.wait(1)
            return PHOTO
        self.get.side_effect = delayed
        with ThreadPoolExecutor(2) as executor:
            first = executor.submit(preview_url, EMAIL, '')
            self.assertTrue(entered.wait(1))
            second = executor.submit(preview_url, EMAIL, '')
            release.set()
            self.assertEqual(first.result(), second.result())
        self.get.assert_called_once()
