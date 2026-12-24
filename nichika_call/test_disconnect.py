"""Offline lifecycle checks. Hold each provider stage open until the browser hangs up."""
import asyncio
from types import SimpleNamespace
import unittest
from unittest.mock import MagicMock, patch

from nichika_call import duplex, engine
from nichika_call.test_preview import Browser, VoiceSocket


class EarlyDisconnectTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.browser = Browser()
        self.fish = VoiceSocket()
        self.enterContext(patch.object(duplex, 'os', SimpleNamespace(environ={})))
        self.enterContext(patch.object(duplex.urllib.request, 'getproxies', return_value={}))
        self.client = self.enterContext(patch.object(duplex.aiohttp, 'ClientSession'))
        self.connect = MagicMock()
        self.connect.return_value.__aenter__.return_value = self.fish
        self.client.return_value.__aenter__.return_value.ws_connect = self.connect
        self.model = self.enterContext(patch.object(engine, '_stream', MagicMock()))
        self.lock = asyncio.Lock()

    def start(self):
        async def call():
            async with self.lock:
                await duplex.converse(self.browser, 'fake', 'outgoing')
        task = asyncio.create_task(call())
        async def cleanup():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self.addAsyncCleanup(cleanup)
        return task

    async def expect_hangup(self, task):
        with self.assertRaisesRegex(duplex.EndCall, '已挂断'):
            await asyncio.wait_for(task, 1)
        self.assertFalse(self.lock.locked())
        self.assertTrue(self.browser.output.empty())
        self.model.assert_not_called()

    async def test_already_closed_never_dials(self):
        self.browser.feed(None)
        await self.expect_hangup(self.start())
        self.client.assert_not_called()

    async def test_hangup_cancels_in_flight_connection(self):
        entering, cancelled = asyncio.Event(), asyncio.Event()

        async def connect():
            entering.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.connect.return_value.__aenter__.side_effect = connect
        task = self.start()
        await asyncio.wait_for(entering.wait(), 1)
        self.browser.feed(None)
        await self.expect_hangup(task)
        self.assertTrue(cancelled.is_set())
        self.client.return_value.__aexit__.assert_awaited_once()
        self.assertFalse(self.fish.sent)

    async def test_hangup_before_first_answer_cancels_handshake_and_skips_greeting(self):
        waiting, cancelled = asyncio.Event(), asyncio.Event()

        async def stalled():
            waiting.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        self.fish.receive = stalled
        task = self.start()
        await asyncio.wait_for(waiting.wait(), 1)
        self.browser.feed(None)
        await self.expect_hangup(task)
        self.assertTrue(cancelled.is_set())
        self.connect.return_value.__aexit__.assert_awaited_once()
        self.assertEqual([p['type'] for p in self.fish.sent], ['session.start'])

    async def test_close_frame_already_waiting_when_provider_comes_online(self):
        async def handshake():
            self.browser.feed(None)
            self.fish.emit('session.started', audio={'output_sample_rate': 16000})
            return self.fish

        self.connect.return_value.__aenter__.side_effect = handshake
        await self.expect_hangup(self.start())
        self.connect.return_value.__aexit__.assert_awaited_once()

    async def test_hangup_while_stopping_a_reply_does_not_swallow_outer_cancellation(self):
        processing, stopping = asyncio.Event(), asyncio.Event()

        async def reply():
            try:
                processing.set()
                await asyncio.Event().wait()
            finally:
                stopping.set()
                await asyncio.Event().wait()

        child = asyncio.create_task(reply())
        await asyncio.wait_for(processing.wait(), 1)
        parent = asyncio.create_task(duplex.cancel(child))
        await asyncio.wait_for(stopping.wait(), 1)
        parent.cancel()
        with self.assertRaises(asyncio.CancelledError):
            await asyncio.wait_for(parent, 1)
        self.assertTrue(child.done())
