"""In-memory preview integration. No sockets, .env files, credentials or provider calls."""

import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from aiohttp import web, WSMsgType
import msgpack

from nichika_call import __main__ as preview
from nichika_call import duplex, engine


def request(mode='phone', secret='admin', origin='http://localhost:5173', remote='127.0.0.1', character=None):
    query = {'mode': mode}
    if character is not None:
        query['character'] = character
    return SimpleNamespace(host='localhost:5173', remote=remote, query=query, match_info={'mode': mode},
                           headers={'Origin': origin, 'X-Admin-Secret': secret})


class Browser:
    """WebSocket test double. Client frames go in; server frames come out."""
    def __init__(self):
        self.inbox = asyncio.Queue()
        self.output = asyncio.Queue()
        self.closed = False
        self.prepared = False

    def feed(self, body):
        if isinstance(body, bytes):
            packet = SimpleNamespace(type=WSMsgType.BINARY, data=body)
        elif body is None:
            packet = SimpleNamespace(type=WSMsgType.CLOSE, data=None)
        else:
            packet = SimpleNamespace(type=WSMsgType.TEXT, data=json.dumps(body))
        self.inbox.put_nowait(packet)

    async def prepare(self, _):
        self.prepared = True

    async def close(self):
        self.closed = True

    async def receive(self, timeout=None):
        return await self.inbox.get()

    async def receive_json(self, timeout=None):
        return json.loads((await self.receive()).data)

    async def __aiter__(self):
        while True:
            item = await self.receive()
            if item.type == WSMsgType.CLOSE:
                return
            yield item

    async def send_json(self, body):
        await self.output.put(body)

    send_bytes = send_json

    async def expect(self, kind):
        value = await asyncio.wait_for(self.output.get(), 2)
        if not isinstance(value, dict) or value['type'] != kind:
            raise AssertionError(f'Expected {kind}, received {value!r}')
        return value


class VoiceSocket:
    def __init__(self):
        self.inbox = asyncio.Queue()
        self.sent = []
        self.heard = asyncio.Event()

    def emit(self, kind, /, **fields):
        packed = msgpack.packb({'type': kind, **fields}, use_bin_type=True)
        self.inbox.put_nowait(SimpleNamespace(type=WSMsgType.BINARY, data=packed))

    async def receive(self):
        return await self.inbox.get()

    async def send_bytes(self, data):
        frame = msgpack.unpackb(data, raw=False)
        self.sent.append(frame)
        if frame['type'] == 'audio' and any(frame['data']):
            self.heard.set()


class PreviewTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        # Patch module references, leaving the host environment and asyncio clock alone.
        self.env = {'SLEEPY_ADMIN_SECRET': 'admin', 'FISH_AUDIO_API_KEY': 'fake-voice'}
        self.now = 100.0
        fake_os = SimpleNamespace(environ=self.env)
        self.enterContext(patch.object(preview, 'os', fake_os))
        self.enterContext(patch.object(duplex, 'os', fake_os))
        self.enterContext(patch.object(preview, 'time', SimpleNamespace(monotonic=lambda: self.now)))
        self.enterContext(patch.object(preview, 'configured', return_value=True))
        self.enterContext(patch.object(duplex.urllib.request, 'getproxies', return_value={}))
        self.browser = Browser()
        self.socket = self.enterContext(patch.object(web, 'WebSocketResponse', return_value=self.browser))
        self.fish = VoiceSocket()
        self.connect = MagicMock()
        self.connect.return_value.__aenter__.return_value = self.fish
        self.client = self.enterContext(patch.object(duplex.aiohttp, 'ClientSession'))
        self.client.return_value.__aenter__.return_value.ws_connect = self.connect
        self.messages = []

        async def stream(history):
            self.messages.append(history)
            yield 'もしもし。\n喂。\nsmile1' if self.phone else '你好。\nsmile1'

        self.phone = True
        self.enterContext(patch.object(engine, '_stream', stream))
        self.quota = preview.Quota(':memory:')
        with patch.object(preview, 'Quota', return_value=self.quota):
            app = preview.create_app(':memory:')
        app.freeze()
        self.addAsyncCleanup(app.cleanup)
        routes = {route.method: route.handler for route in app.router.routes()}
        self.access, self.channel = routes['POST'], routes['GET']

    async def test_plain_http_keeps_the_upgrade_error(self):
        async def not_websocket(_):
            raise web.HTTPBadRequest()
        self.browser.prepare = not_websocket
        with self.assertRaises(web.HTTPBadRequest):
            await self.channel(request())
        self.assertFalse(self.browser.closed)
        self.connect.assert_not_called()

    async def ticket(self, mode='phone', character=None):
        reply = await self.access(request(mode, character=character))
        self.assertEqual(reply.headers['Cache-Control'], 'no-store')
        data = json.loads(reply.text)
        self.assertEqual(data['seconds'], preview.MAX_CALL)
        self.assertEqual(data['character'], character if character is not None else 'nichika')
        return data['ticket']

    async def rejected(self, ticket, reason, occasion='outgoing'):
        browser = Browser()
        self.socket.return_value = browser
        browser.feed({'ticket': ticket, 'occasion': occasion})
        await asyncio.wait_for(self.channel(request()), 2)
        self.assertIn(reason, (await browser.expect('end'))['message'])
        self.assertTrue(browser.closed)

    def totals(self):
        return self.quota.db.execute('SELECT seconds, messages FROM usage').fetchone()

    async def call(self, occasion='outgoing', character=None):
        self.browser.feed({'ticket': await self.ticket(character=character), 'occasion': occasion})
        self.fish.emit('session.started', audio={'output_sample_rate': 16000})
        task = asyncio.create_task(self.channel(request()))
        self.addAsyncCleanup(duplex.cancel, task)
        await self.browser.expect('ready')
        return task

    async def test_only_local_admin_can_mint_and_origin_is_checked_again_for_socket(self):
        for invalid in [request(secret=''), request(secret='wrong'), request(origin=''),
                        request(origin='http://localhost:4401'), request(remote='192.0.2.1')]:
            with self.assertRaises(web.HTTPForbidden):
                await self.access(invalid)
        with self.assertRaises(web.HTTPForbidden):
            await self.channel(request(origin='https://other.invalid'))
        self.env.clear()
        with self.assertRaises(web.HTTPForbidden):
            await self.access(request(secret=''))
        self.env['SLEEPY_ADMIN_SECRET'] = 'admin'
        with self.assertRaises(web.HTTPServiceUnavailable):
            await self.access(request())
        self.client.assert_not_called()

    async def test_only_admin_can_choose_an_allowlisted_character(self):
        for mode in ('chat', 'phone'):
            for character in ('priestess', 'nichika'):
                with self.assertRaises(web.HTTPForbidden):
                    await self.access(request(mode, secret='', character=character))
            for character in ('', '../static.md', 'static', 'other'):
                with self.assertRaises(web.HTTPBadRequest):
                    await self.access(request(mode, character=character))
        self.assertIsNone(self.totals())
        self.client.assert_not_called()

    async def test_first_frame_cannot_replace_the_ticket_role_or_voice(self):
        for field in ('character', 'voice', 'reference_id', 'persona'):
            ticket = await self.ticket(character='priestess')
            ws = Browser()
            self.socket.return_value = ws
            ws.feed({'ticket': ticket, field: 'nichika'})
            await asyncio.wait_for(self.channel(request()), 2)
            self.assertIn('许可失效', (await ws.expect('end'))['message'])
            await self.rejected(ticket, '许可失效')
        await self.rejected(await self.ticket('chat', 'priestess'), '许可失效')
        self.assertIsNone(self.totals())
        self.client.assert_not_called()

    async def test_chat_persona_and_history_belong_to_the_ticket(self):
        self.phone = False
        for character, name, other in [('priestess', '普瑞赛斯', '七草日花'), ('nichika', '七草日花', '普瑞赛斯')]:
            ws = Browser()
            self.socket.return_value = ws
            ws.feed({'ticket': await self.ticket('chat', character)})
            ws.feed({'text': '你好', 'persona': 'not-a-persona'})
            ws.feed(None)
            # Neither socket query parameters nor message metadata select the role.
            await self.channel(request('chat', character='nichika'))
            await ws.expect('ready')
            await ws.expect('text')
            self.assertIn((await ws.expect('done'))['pose'], engine.POSES)
            history = self.messages[-1]
            self.assertEqual(len(history), 2)
            self.assertIn(name, history[0]['content'])
            self.assertNotIn(other, history[0]['content'])
            self.assertIn('中文口语', history[0]['content'])
            self.assertNotIn('not-a-persona', str(history))
        self.assertEqual(self.totals(), (0, 2))
        self.client.assert_not_called()

    async def test_priestess_call_uses_static_persona_and_independent_community_voice(self):
        self.env['NICHIKA_VOICE_ID'] = 'nichika-only'
        task = await self.call('signal', 'priestess')
        await self.browser.expect('thinking')
        await self.browser.expect('text')
        self.assertEqual((await self.browser.expect('done'))['translation'], '喂。')
        self.assertEqual(self.fish.sent[0]['voice']['reference_id'], '19f22e57341749dd8927ede8f3b03766')
        self.assertEqual(self.fish.sent[0]['language'], 'ja')
        system = self.messages[0][0]['content']
        self.assertIn('普瑞赛斯', system)
        self.assertIn('日语口语', system)
        self.assertNotIn('七草日花', system)
        self.assertIn('未知信号', self.messages[0][-1]['content'])
        with self.assertRaises(web.HTTPConflict):
            await self.ticket(character='nichika')
        self.browser.feed(None)
        await asyncio.wait_for(task, 2)
        self.assertEqual(self.totals(), (1, 0))

    async def test_priestess_voice_overridden_only_by_server_configuration(self):
        self.env['PRIESTESS_VOICE_ID'] = 'priestess-only'
        task = await self.call(character='priestess')
        self.assertEqual(self.fish.sent[0]['voice']['reference_id'], 'priestess-only')
        self.browser.feed(None)
        await asyncio.wait_for(task, 2)

    async def test_expired_forged_or_unknown_occasion_never_dials(self):
        expired = await self.ticket()
        self.now += 46
        await self.rejected(expired, '许可失效')
        await self.rejected('invented', '许可失效')
        ticket = await self.ticket()
        await self.rejected(ticket, '许可失效', 'other')
        await self.rejected(ticket, '许可失效')
        self.assertIsNone(self.totals())
        self.client.assert_not_called()

    async def test_absolute_call_deadline_includes_connection_setup(self):
        self.browser.feed({'ticket': await self.ticket()})
        with patch.object(duplex, 'converse') as dial:
            await self.channel(request())
        dial.assert_awaited_once()
        self.assertEqual(dial.await_args.kwargs['call_deadline'], self.now + preview.MAX_CALL)

    async def test_call_reservation_busy_replay_and_cleanup(self):
        unused = await self.ticket()
        ticket = await self.ticket()
        self.browser.feed({'ticket': ticket})
        self.fish.emit('session.started', audio={'output_sample_rate': 16000})
        task = asyncio.create_task(self.channel(request()))
        self.addAsyncCleanup(duplex.cancel, task)
        await self.browser.expect('ready')
        self.assertEqual(self.totals(), (preview.MAX_CALL, 0))
        with self.assertRaises(web.HTTPConflict):
            await self.ticket()
        await self.rejected(unused, '占线')
        self.now += 7.2
        self.browser.feed(None)
        await asyncio.wait_for(task, 2)
        self.assertTrue(self.browser.closed)
        self.assertEqual(self.totals(), (8, 0))
        self.connect.return_value.__aexit__.assert_awaited_once()
        await self.rejected(ticket, '许可失效')
        self.connect.assert_called_once()
        self.assertTrue(await self.ticket())

    async def test_limits_do_not_leak_between_text_and_voice(self):
        ticket = await self.ticket()
        self.assertTrue(self.quota.reserve(seconds=preview.DAILY_SECONDS, messages=149))
        for character in ('nichika', 'priestess'):
            with self.assertRaises(preview.web.HTTPTooManyRequests):
                await self.access(request(character=character))
        await self.rejected(ticket, '额度不足')
        self.client.assert_not_called()
        self.assertTrue(self.quota.reserve(messages=1))
        self.assertIsNone(self.quota.reserve(messages=1))
        self.assertEqual(self.totals(), (preview.DAILY_SECONDS, 150))

    async def test_production_admin_origin_and_separate_permissions(self):
        with patch.dict(self.env, {'NICHIKA_PUBLIC_ORIGIN': 'https://tonks.top'}):
            with self.assertRaises(web.HTTPForbidden):
                await self.access(request('chat'))
            with self.assertRaises(web.HTTPForbidden):
                await self.access(request('chat', secret='', origin='https://tonks.top'))
            with self.assertRaises(web.HTTPForbidden):
                await self.access(request('chat', remote='192.0.2.1', origin='https://tonks.top'))
            response = await self.access(request('chat', origin='https://tonks.top'))
            self.assertEqual(response.headers['Cache-Control'], 'no-store')
        await self.rejected(json.loads(response.text)['ticket'], '许可失效')
        with patch.object(preview, 'read_key', return_value=''):
            self.assertTrue(await self.ticket('chat'))
            with self.assertRaises(web.HTTPServiceUnavailable):
                await self.ticket('phone')

    async def test_no_ticket_or_phone_ticket_cannot_start_chat(self):
        for packet in ({'text': 'hello'}, {'ticket': await self.ticket()}):
            ws = Browser()
            self.socket.return_value = ws
            ws.feed(packet)
            await self.channel(request('chat'))
            await ws.expect('end')
        self.assertEqual(self.messages, [])
        self.assertIsNone(self.totals())

    async def test_voice_outage_blocks_only_calls_and_is_temporarily_cached(self):
        with patch.dict(self.env, {'NICHIKA_PUBLIC_ORIGIN': 'https://tonks.top'}), \
                patch.object(duplex, 'reachable', return_value=False) as probe:
            for _ in range(2):
                with self.assertRaises(web.HTTPBadGateway):
                    await self.access(request(origin='https://tonks.top'))
            probe.assert_awaited_once()
            await self.access(request('chat', origin='https://tonks.top'))
            self.now += 16
            probe.return_value = True
            await self.access(request(origin='https://tonks.top'))
            self.assertEqual(probe.await_count, 2)
            self.assertIsNone(self.totals())

    async def test_billing_key_does_not_replace_voice_key(self):
        self.assertEqual(preview.billing_key(), 'fake-voice')
        with patch.dict(self.env, {'NICHIKA_BILLING_KEY_FILE': 'billing'}), \
                patch.object(preview, 'from_file', return_value='read-only'):
            self.assertEqual(preview.billing_key(), 'read-only')
            self.assertEqual(preview.read_key(), 'fake-voice')

    async def test_text_chat_streams_turns_and_enforces_shared_minute_limit(self):
        self.phone = False
        self.browser.feed({'ticket': await self.ticket('chat')})
        for _ in range(15):
            self.browser.feed({'text': '你好'})
        self.browser.feed(None)
        await self.channel(request('chat', secret=''))
        await self.browser.expect('ready')
        for _ in range(15):
            self.assertEqual((await self.browser.expect('text'))['delta'], '你好。')
            self.assertEqual((await self.browser.expect('done'))['pose'], 'smile1')
        self.assertIn('你好。', self.messages[1][-2]['content'])
        blocked = Browser()
        self.socket.return_value = blocked
        blocked.feed({'ticket': await self.ticket('chat', 'priestess')})
        blocked.feed({'text': '再来一次'})
        blocked.feed(None)
        await self.channel(request('chat', secret=''))
        await blocked.expect('ready')
        await blocked.expect('retry')
        self.assertEqual(self.totals(), (0, 15))
        self.assertEqual(len(self.messages), 15)
        self.client.assert_not_called()

    async def test_chat_recovers_from_provider_error_then_rejects_oversize_input(self):
        async def fail(_):
            raise engine.ProviderError('offline')
            yield

        self.browser.feed({'ticket': await self.ticket('chat')})
        self.browser.feed({'text': '你好'})
        self.browser.feed({'text': '字' * 501})
        self.browser.feed(None)
        with patch.object(engine, '_stream', fail):
            await self.channel(request('chat'))
        await self.browser.expect('ready')
        await self.browser.expect('retry')
        await self.browser.expect('end')
        self.assertEqual(self.totals(), (0, 1))
        self.assertTrue(self.browser.closed)

    async def test_phone_carries_binary_audio_and_never_speaks_subtitles_or_actions(self):
        self.env['PRIESTESS_VOICE_ID'] = 'priestess-only'
        task = await self.call('birthday')
        await self.browser.expect('thinking')
        await self.browser.expect('text')
        self.assertEqual((await self.browser.expect('done'))['translation'], '喂。')
        self.assertIn('生日', self.messages[0][-1]['content'])
        start = self.fish.sent[0]
        self.assertEqual(start['type'], 'session.start')
        self.assertEqual(start['language'], 'ja')
        self.assertEqual(start['voice']['reference_id'], 'b3757a5a71ba4078be1e25b446190975')
        spoken = [f for f in self.fish.sent if f['type'] == 'reply.text']
        self.assertEqual(''.join(f['text'] for f in spoken), 'もしもし。')
        self.assertTrue(spoken[-1]['last'])
        self.browser.feed(b'x' * duplex.FRAME)
        await asyncio.wait_for(self.fish.heard.wait(), 2)
        self.fish.emit('audio', data=b'voice')
        self.assertEqual(await asyncio.wait_for(self.browser.output.get(), 2), b'voice')
        self.fish.emit('error', recoverable=False)
        await asyncio.wait_for(task, 2)
        await self.browser.expect('end')
        self.assertTrue(self.browser.closed)
        self.connect.return_value.__aexit__.assert_awaited_once()
        self.assertTrue(await self.ticket())

    async def test_interruption_cancels_active_generation_and_only_keeps_spoken_prefix(self):
        cancelled = asyncio.Event()

        async def stream(history):
            self.messages.append(history)
            if len(self.messages) == 1:
                try:
                    yield 'ねえ、今は大丈夫？'
                    await asyncio.Event().wait()
                finally:
                    cancelled.set()
            else:
                yield 'もちろん。\n当然啦。\nsmile3'

        with patch.object(engine, '_stream', stream):
            task = await self.call()
            await self.browser.expect('thinking')
            await self.browser.expect('text')
            self.fish.emit('reply.interrupted', reply_id='r0', heard_text='ねえ、')
            await self.browser.expect('interrupt')
            self.assertTrue(cancelled.is_set())
            self.fish.emit('turn.committed', text='等一下！')
            await self.browser.expect('interrupt')
            self.assertEqual((await self.browser.expect('thinking'))['text'], '等一下！')
            await self.browser.expect('text')
            await self.browser.expect('done')
            self.assertEqual(self.messages[1][-2]['content'], 'ねえ、')
            self.assertFalse(any(f.get('reply_id') == 'r0' and f.get('last') for f in self.fish.sent))
            self.browser.feed(None)
            await asyncio.wait_for(task, 2)

    async def test_hanging_up_cancels_pending_dialogue_and_releases_the_slot(self):
        started, cancelled = asyncio.Event(), asyncio.Event()

        async def block(_):
            try:
                started.set()
                await asyncio.Event().wait()
                yield
            finally:
                cancelled.set()

        with patch.object(engine, '_stream', block):
            task = await self.call()
            await asyncio.wait_for(started.wait(), 2)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task
        self.assertTrue(cancelled.is_set())
        self.assertTrue(self.browser.closed)
        self.assertTrue(await self.ticket())
        self.assertLess(self.totals()[0], preview.MAX_CALL)
        self.connect.return_value.__aexit__.assert_awaited_once()
