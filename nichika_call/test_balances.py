"""Balance endpoint fixtures. No environment, credentials, sockets, or provider calls."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from nichika_call import balances


class WalletTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.config = SimpleNamespace(api_key='main-test', official_endpoint=True, search_api_key='')
        self.enterContext(patch.object(balances, 'PetAIConfig', SimpleNamespace(from_env=lambda: self.config)))
        self.enterContext(patch.object(balances.urllib.request, 'getproxies', return_value={}))
        self.enterContext(patch.object(balances.aiohttp, 'ClientSession', self.session))
        self.enterContext(patch.object(balances, '_cached', None))
        self.enterContext(patch.object(balances, '_lock', asyncio.Lock()))
        self.now = 0.0
        self.enterContext(patch.object(balances, 'time', SimpleNamespace(monotonic=lambda: self.now)))
        self.calls = []
        self.concurrent = self.peak = 0
        self.payload = {
            'main-test': (200, {'balance_infos': [
                {'currency': 'CNY', 'total_balance': '3.0500', 'granted_balance': '1.05', 'topped_up_balance': '2.0'},
                {'currency': 'USD', 'total_balance': '0.00'}], 'is_available': False}),
            'fish-test': (200, {'credit': '0.01234567', 'user_id': 'private', 'balance': 42}),
            'search-test': (200, {'balance_infos': [{'currency': 'CNY', 'total_balance': '4'}]}),
        }

    @asynccontextmanager
    async def session(self, *, timeout, cookie_jar):
        self.assertLessEqual(timeout.total, 5)
        self.assertIsInstance(cookie_jar, balances.aiohttp.DummyCookieJar)
        yield self

    @asynccontextmanager
    async def get(self, url, *, headers, allow_redirects, proxy):
        self.assertFalse(allow_redirects)
        key = headers['Authorization'].removeprefix('Bearer ')
        self.calls.append((url, key))
        self.concurrent += 1
        self.peak = max(self.peak, self.concurrent)
        try:
            await asyncio.sleep(0)
            result = self.payload[key]
            if isinstance(result, BaseException):
                raise result
            status, body = result
            raw = body if isinstance(body, bytes) else json.dumps(body).encode()

            async def chunks(size):
                for offset in range(0, len(raw), size):
                    yield raw[offset:offset + size]

            yield SimpleNamespace(status=status, content=SimpleNamespace(iter_chunked=chunks))
        finally:
            self.concurrent -= 1

    async def test_parallel_requests_single_snapshot_ttl_and_no_private_data(self):
        results = await asyncio.gather(*(balances.get_balances('fish-test') for _ in range(10)))
        self.assertEqual(self.peak, 2)
        self.assertEqual(self.calls, [(balances.DEEPSEEK_URL, 'main-test'), (balances.FISH_URL, 'fish-test')])
        first = results[0]
        self.assertEqual(datetime.fromisoformat(first['checked_at']).utcoffset(), timedelta(0))
        deepseek, fish = first['providers']
        self.assertFalse(deepseek['available'])
        self.assertEqual(deepseek['balances'], [
            {'currency': 'CNY', 'total': '3.0500', 'granted': '1.05', 'topped_up': '2.0'},
            {'currency': 'USD', 'total': '0.00'}])
        self.assertEqual(fish['balances'], [{'currency': 'USD', 'total': '0.01234567'}])
        for key in ('private', 'main-test', 'fish-test'):
            self.assertNotIn(key, repr(balances._cached))
            self.assertNotIn(key, json.dumps(first))
        fish['balances'].clear()
        self.now = 59
        self.assertEqual(await balances.get_balances('fish-test'), results[1])
        self.assertEqual(len(self.calls), 2)
        self.now = 60
        await balances.get_balances('fish-test')
        self.assertEqual(len(self.calls), 4)

    async def test_distinct_search_account_and_key_rotation(self):
        self.config.search_api_key = 'main-test'
        report = await balances.get_balances('')
        self.assertEqual([row['status'] for row in report['providers']], ['ok', 'not_configured'])
        self.assertEqual(len(self.calls), 1)
        self.config.search_api_key = 'search-test'
        report = await balances.get_balances('fish-test')
        self.assertEqual(self.peak, 3)
        self.assertEqual(report['providers'][2]['id'], 'deepseek_search')
        self.assertEqual(self.calls[-1], (balances.DEEPSEEK_URL, 'search-test'))
        self.assertEqual(report['providers'][2]['balances'][0]['total'], '4')

    async def test_proxy_key_is_never_sent_to_deepseek(self):
        self.config.official_endpoint = False
        self.config.search_api_key = 'main-test'
        report = await balances.get_balances('')
        self.assertEqual([row['status'] for row in report['providers']], ['not_configured'] * 2)
        self.assertFalse(self.calls)
        self.config.search_api_key = 'search-test'
        await balances.get_balances('')
        self.assertEqual(self.calls, [(balances.DEEPSEEK_URL, 'search-test')])

    async def test_failures_are_isolated_and_never_echo_server_data(self):
        for result, status in [
            ((401, 'secret'), 'unauthorized'), ((403, 'secret'), 'unauthorized'),
            ((429, 'secret'), 'rate_limited'), ((302, 'secret'), 'unavailable'),
            ((500, 'secret'), 'unavailable'), ((200, b'not json'), 'unavailable'),
            ((200, {'credit': 'NaN'}), 'unavailable'),
            ((200, {'credit': '1.25', 'pad': 'x' * 17000}), 'unavailable'),
            ((200, {'credit': 'secret'}), 'unavailable'), (TimeoutError('secret'), 'unavailable'),
        ]:
            self.now += 61
            self.payload['fish-test'] = result
            result = await balances.get_balances('fish-test')
            good, bad = result['providers']
            self.assertEqual(good['status'], 'ok')
            self.assertEqual(bad['status'], status)
            self.assertEqual(bad['balances'], [])
            self.assertNotIn('secret', json.dumps(result))
