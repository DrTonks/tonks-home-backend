"""Offline visitor tests. Never contact a provider or bind a real socket."""
import asyncio
import json
import unittest
from unittest.mock import patch

from aiohttp import web

from . import __main__ as api
from . import engine, guest
from .test_preview import Browser, request


class VisitorTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.now = 100
        self.day = '2026-12-24'
        self.env = {'SLEEPY_ADMIN_SECRET': 'fixture', 'NICHIKA_PUBLIC_ORIGIN': 'https://tonks.top'}
        self.enterContext(patch.dict(api.os.environ, self.env, clear=True))
        self.enterContext(patch.object(guest, 'today', lambda: self.day))
        self.enterContext(patch.object(guest, 'time', type('Clock', (), {'monotonic': lambda: self.now})))
        self.enterContext(patch.object(guest, 'configured', return_value=True))
        self.enterContext(patch.object(api, 'configured', return_value=True))
        self.calls = []

        async def generate(messages, *, max_tokens):
            self.calls.append((messages, max_tokens))
            yield '试试这首歌吧。\nsmile1'

        self.enterContext(patch.object(engine, '_stream', generate))
        self.quota = api.Quota(':memory:')
        with patch.object(api, 'Quota', return_value=self.quota):
            app = api.create_app(':memory:')
        app.freeze()
        self.addAsyncCleanup(app.cleanup)
        routes = {route.resource.canonical: route.handler for route in app.router.routes()}
        self.access = routes['/api/nichika/guest-access']
        self.channel = routes['/api/nichika/guest-chat']
        self.admin_access = routes['/api/nichika/access']
        self.admin_ws = routes['/api/nichika/{mode}']
        self.balances = routes['/api/nichika/balances']

    def client(self, number=1, ip='192.0.2.3', character='nichika'):
        req = request('chat', secret='', character=character, origin=self.env['NICHIKA_PUBLIC_ORIGIN'])
        req.headers.update({'X-Visitor-Id': f'{number:032x}', 'X-Tonks-Client-IP': ip})
        return req

    async def ticket(self, req):
        response = await self.access(req)
        self.assertEqual(response.status, 200, response.text)
        self.assertEqual(response.headers['Cache-Control'], 'no-store')
        return json.loads(response.text)

    async def session(self, req, ticket, *payloads, channel=None):
        ws = Browser()
        ws.feed({'ticket': ticket} if isinstance(ticket, str) else ticket)
        for data in payloads:
            ws.feed(data)
        ws.feed(None)
        with patch.object(web, 'WebSocketResponse', return_value=ws):
            await (channel or self.channel)(req)
        self.assertTrue(ws.closed)
        return [ws.output.get_nowait() for _ in range(ws.output.qsize())]

    async def send(self, req, count):
        grant = await self.ticket(req)
        self.assertEqual(grant['limit'], 5)
        self.assertEqual(grant['character'], req.query['character'])
        frames = await self.session(req, grant['ticket'], *([{'text': '今天听什么歌？'}] * count))
        expected = {'type': 'ready', 'remaining': grant['remaining']}
        if grant['character'] == 'priestess':
            expected['cameo'] = 1
        self.assertEqual(frames[0], expected)
        return frames

    async def test_portrait_scene_is_optional_and_uses_only_known_values(self):
        req = self.client(character='priestess')
        scene = dict(stage=2, duration=0, interaction='badge', music='quiet', weather=1)
        body = {'text': '这张照片？', 'cameo': scene}
        grant = await self.ticket(req)
        frames = await self.session(req, grant['ticket'], body, {'text': '谢谢'})
        self.assertEqual(frames[0]['cameo'], 1)
        self.assertEqual(frames[-1]['remaining'], 3)
        self.assertIn('工作证', self.calls[0][0][0]['content'])
        self.assertIn('晴夜', self.calls[0][0][0]['content'])
        self.assertNotIn('工作证', self.calls[1][0][0]['content'])
        self.assertFalse(engine.cameo_scene(body, 'nichika'))
        for bad in (dict(interaction='custom'), dict(music=[]), dict(stage=True), dict(weather=39),
                    dict(duration=-1), dict(history=[])):
            self.assertFalse(engine.cameo_scene(dict(body, cameo=dict(scene, **bad)), 'priestess'))
        bad = dict(body, cameo=dict(scene, history=[]))
        await self.session(req, (await self.ticket(req))['ticket'], bad)
        self.assertEqual(len(self.calls), 2)

    async def test_both_characters_share_only_guest_quota_and_keep_no_plaintext(self):
        # A full admin pool cannot block visitors or be charged by them.
        self.assertTrue(self.quota.reserve(messages=150))
        req = self.client()
        frames = await self.send(req, 2)
        self.assertEqual(frames[-1]['remaining'], 3)
        self.assertIn('七草日花', self.calls[0][0][0]['content'])
        req = self.client(character='priestess', ip='192.0.2.9')
        frames = await self.send(req, 4)
        self.assertIn('普瑞赛斯', self.calls[-1][0][0]['content'])
        self.assertEqual([f['remaining'] for f in frames if f['type'] == 'done'], [2, 1, 0])
        self.assertEqual(frames[-1]['code'], 'daily_limit')
        self.assertEqual(frames[-1]['remaining'], 0)
        self.assertEqual([ceiling for _, ceiling in self.calls], [160] * 5)
        self.assertEqual((await self.access(self.client())).status, 429)
        self.assertEqual(self.quota.db.execute('SELECT messages FROM usage').fetchone(), (150,))
        rows = self.quota.db.execute('SELECT day, scope, used FROM guest_chat').fetchall()
        self.assertTrue(all(isinstance(scope, bytes) and scope != req.headers['X-Visitor-Id'].encode()
                            and (scope == b'site' or len(scope) == 32) for _, scope, _ in rows))
        self.day = '2026-12-25'
        self.assertEqual((await self.send(req, 1))[-1]['remaining'], 4)
        self.assertEqual(self.quota.db.execute('SELECT DISTINCT day FROM guest_chat').fetchall(), [(self.day,)])

    async def test_ticket_is_single_use_mode_network_day_and_origin_bound(self):
        req = self.client()
        ticket = (await self.ticket(req))['ticket']
        self.now += 46
        self.assertEqual((await self.session(req, ticket))[0]['type'], 'end')
        ticket = (await self.ticket(req))['ticket']
        self.assertEqual((await self.session(self.client(ip='192.0.2.20'), ticket))[0]['type'], 'end')
        self.assertEqual((await self.session(req, ticket))[0]['type'], 'end')
        ticket = (await self.ticket(req))['ticket']
        self.day = '2026-12-25'
        self.assertEqual((await self.session(req, ticket))[0]['type'], 'end')
        for extra in ({'occasion': 'birthday'}, {'character': 'priestess'}):
            ticket = (await self.ticket(req))['ticket']
            self.assertEqual((await self.session(req, {'ticket': ticket, **extra}))[0]['type'], 'end')
        self.assertEqual(self.calls, [])

    async def test_no_guest_grant_for_admin_calls_chat_or_balances(self):
        req = self.client()
        ticket = (await self.ticket(req))['ticket']
        for mode in ('phone', 'chat'):
            req.match_info['mode'] = req.query['mode'] = mode
            with self.assertRaises(web.HTTPForbidden):
                await self.admin_access(req)
            self.assertEqual((await self.session(req, ticket, channel=self.admin_ws))[0]['type'], 'end')
        with self.assertRaises(web.HTTPForbidden):
            await self.balances(req)
        req.query['mode'] = 'phone'
        self.assertEqual((await self.access(req)).status, 403)
        self.assertEqual(self.calls, [])

    async def test_no_proxy_fallback_or_claimed_client_headers(self):
        for key, value in [('Origin', 'https://invalid.example'), ('X-Visitor-Id', 'bad'),
                           ('X-Tonks-Client-IP', 'invalid')]:
            req = self.client()
            req.headers[key] = value
            self.assertIn((await self.access(req)).status, (403, 503))
        req = self.client()
        del req.headers['X-Tonks-Client-IP']
        req.headers['X-Forwarded-For'] = '192.0.2.55'
        self.assertEqual((await self.access(req)).status, 503)
        req = self.client()
        req.remote = '192.0.2.4'
        self.assertEqual((await self.access(req)).status, 403)
        self.assertEqual((await self.channel(req)).status, 403)

    async def test_network_and_site_stop_id_rotation_even_across_visitor_reconnects(self):
        for i in range(10):
            req = self.client(i, f'2001:db8:{i//2}::{i+1}')
            self.now += 61
            await self.send(req, 5)
            if i == 1:
                req = self.client(100, '2001:db8:0::f')
                req.headers['X-Forwarded-For'] = '192.0.2.20'
                self.assertEqual(json.loads((await self.access(req)).text)['code'], 'network_limit')
        self.assertEqual(json.loads((await self.access(self.client(120))).text)['code'], 'site_limit')
        self.assertEqual(len(self.calls), 50)
        self.assertTrue(self.quota.reserve(messages=150))

    async def test_other_tab_is_refused_until_the_first_closes(self):
        req = self.client()
        ticket = (await self.ticket(req))['ticket']
        ws = Browser()
        ws.feed({'ticket': ticket})
        with patch.object(web, 'WebSocketResponse', return_value=ws):
            task = asyncio.create_task(self.channel(req))
            try:
                await ws.expect('ready')
                self.assertEqual((await self.access(self.client(character='priestess'))).status, 409)
            finally:
                ws.feed(None)
                await asyncio.wait_for(task, 2)
        self.assertEqual((await self.ticket(req))['remaining'], 5)

    async def test_invalid_input_does_not_consume_but_provider_failures_do(self):
        req = self.client()
        for packet in ({'text': '💬' * 101}, {'text': '空\x00'}, {'history': [], 'text': '你好'}):
            token = (await self.ticket(req))['ticket']
            self.assertEqual((await self.session(req, token, packet))[-1]['type'], 'end')
        self.assertEqual(self.calls, [])

        async def fail(messages, *, max_tokens):
            raise engine.ProviderError('fixture')
            yield

        with patch.object(engine, '_stream', fail):
            frames = await self.send(req, 1)
        self.assertEqual(frames[-1]['type'], 'retry')
        self.assertEqual(frames[-1]['remaining'], 4)
        self.assertEqual((await self.ticket(req))['remaining'], 4)


    async def test_guest_slots_and_rate_limits_never_consume_admin_capacity(self):
        req = self.client()
        for visitor in range(10):
            await self.ticket(self.client(visitor))
        response = await self.access(req)
        self.assertEqual(response.status, 429)
        self.assertEqual(json.loads(response.text)['code'], 'rate_limit')
        admin = self.client()
        admin.headers['X-Admin-Secret'] = 'fixture'
        self.assertEqual((await self.admin_access(admin)).status, 200)
        self.now += 61
        self.assertEqual((await self.send(req, 5))[-1]['remaining'], 0)
        frames = await self.send(self.client(101), 2)
        self.assertEqual(frames[-1]['message'], guest.MESSAGES['rate_limit'])
        self.assertEqual(len(self.calls), 6)
        self.now += 61
        self.assertEqual((await self.ticket(self.client(101)))['remaining'], 4)

    async def test_active_slots_are_bounded_and_are_released_after_cancellation(self):
        opened = []
        try:
            for visitor in range(4):
                req = self.client(visitor, f'192.0.2.{visitor // 2 + 1}')
                ws = Browser()
                ws.feed({'ticket': (await self.ticket(req))['ticket']})
                with patch.object(web, 'WebSocketResponse', return_value=ws):
                    task = asyncio.create_task(self.channel(req))
                    opened.append(task)
                    await ws.expect('ready')
                if visitor == 1:
                    self.assertEqual((await self.access(self.client(9, '192.0.2.1'))).status, 409)
            self.assertEqual((await self.access(self.client(10, '192.0.2.3'))).status, 409)
        finally:
            for task in opened:
                task.cancel()
            await asyncio.gather(*opened, return_exceptions=True)
        self.assertEqual((await self.access(self.client(10, '192.0.2.3'))).status, 200)

    async def test_local_development_ignores_forwarding_headers_and_switch_can_disable_access(self):
        del api.os.environ['NICHIKA_PUBLIC_ORIGIN']
        req = request('chat', secret='', character='nichika')
        req.headers.update({'X-Visitor-Id': 'a' * 32, 'X-Tonks-Client-IP': '192.0.2.57'})
        service = guest.GuestChat(self.quota.db, api.local_origin, api.os.environ)
        before = service.network(req, self.day)
        req.headers.update({'X-Tonks-Client-IP': '192.0.2.58', 'X-Forwarded-For': '192.0.2.59'})
        self.assertEqual(service.network(req, self.day), before)
        self.assertEqual((await service.access(req)).status, 200)
        api.os.environ['NICHIKA_GUEST_CHAT'] = '0'
        disabled = guest.GuestChat(self.quota.db, api.local_origin, api.os.environ)
        self.assertEqual((await disabled.access(req)).status, 503)
        self.assertEqual((await disabled.channel(req)).status, 503)

    async def test_heartbeats_cannot_keep_a_pending_or_idle_socket_open(self):
        class Heartbeats(Browser):
            pongs = 0

            async def receive(self, timeout=None):
                # Simulate aiohttp consuming control frames in its inner loop, never returning a message.
                while self.inbox.empty():
                    self.pongs += 1
                    await asyncio.sleep(.001)
                return await super().receive(timeout)

        req = self.client()
        for authenticated in (False, True):
            ws = Heartbeats()
            if authenticated:
                ws.feed({'ticket': (await self.ticket(req))['ticket']})
            with patch.object(web, 'WebSocketResponse', return_value=ws), \
                    patch.object(guest, 'HANDSHAKE_SECONDS', .06), patch.object(guest, 'IDLE_SECONDS', .06):
                await asyncio.wait_for(self.channel(req), 2)
            if authenticated:
                await ws.expect('ready')
            self.assertIn('超时', (await ws.expect('end'))['message'])
            self.assertTrue(ws.closed)
            self.assertEqual(self.channel.__self__.connections, 0)
            self.assertFalse(self.channel.__self__.active)
            self.assertGreater(ws.pongs, 0)
        self.assertEqual((await self.ticket(req))['remaining'], 5)
