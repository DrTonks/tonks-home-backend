"""Fish Live 3 transport, one connection per accepted call. No calls while ringing."""
import asyncio
from contextlib import aclosing
import os
import time
import urllib.request

import aiohttp
from aiohttp import WSMsgType
import msgpack

from .engine import Dialogue

URL = 'wss://api.fish.audio/v1/duplex/converse'
# Reference from the same local characters.toml used to render the 13 welcome clips.
VOICE = 'b3757a5a71ba4078be1e25b446190975'
SAMPLE_RATE = 16000
FRAME = 1280  # 40 ms, mono PCM16


class EndCall(Exception):
    pass


async def cancel(task):
    if task:
        task.cancel()
        # Absorb cancellation of this child only. The caller's own cancellation
        # (e.g. a hangup while a reply is being interrupted) must propagate.
        result, = await asyncio.gather(task, return_exceptions=True)
        if isinstance(result, BaseException) and not isinstance(result, asyncio.CancelledError):
            raise result


async def _until_first(*coroutines):
    tasks = [asyncio.create_task(coro) for coro in coroutines]
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in tasks:
            if task in done:
                task.result()
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)


class _BrowserInput:
    """A single reader from the moment of authorization through hangup."""
    def __init__(self, browser):
        self.browser = browser
        self.ready = False
        self.closed = False
        self.microphone = asyncio.Queue(maxsize=6)

    async def listen(self):
        try:
            async for packet in self.browser:
                if packet.type != WSMsgType.BINARY or len(packet.data) != FRAME:
                    break
                if not self.ready:
                    continue
                if self.microphone.full():
                    self.microphone.get_nowait()
                self.microphone.put_nowait(packet.data)
        finally:
            self.closed = True
        raise EndCall('已挂断')


async def reachable():
    """Probe the TLS route without sharing any credentials, audio or dialogue."""
    try:
        timeout = aiohttp.ClientTimeout(total=3)
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.get('https://api.fish.audio/wallet/self/api-credit',
                                   proxy=urllib.request.getproxies().get('https'),
                                   allow_redirects=False) as response:
                return response.status in (200, 401, 403)
    except (aiohttp.ClientError, OSError, TimeoutError):
        return False


async def converse(browser, key, occasion):
    source = _BrowserInput(browser)

    async def dial():
        if source.closed:
            return
        # aiohttp doesn't automatically use the Windows HTTPS proxy for wss://.
        proxy = urllib.request.getproxies().get('https')
        # Bound the close handshake even if the voice server stopped responding.
        timeout = aiohttp.ClientWSTimeout(ws_close=1) if hasattr(aiohttp, 'ClientWSTimeout') else 1.0
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=12)) as session:
            async with session.ws_connect(URL, headers={'Authorization': 'Bearer ' + key},
                                          timeout=timeout, proxy=proxy, max_msg_size=262144) as fish:
                # A completed handshake and a queued browser CLOSE can arrive
                # in the same event-loop turn. Drain the latter before session.start.
                await asyncio.sleep(0)
                if not source.closed:
                    await bridge(source, fish, occasion)

    # A browser can close during DNS/TLS, before session.started, or mid-reply.
    await _until_first(source.listen(), dial())


async def bridge(source, fish, occasion):
    browser = source.browser
    dialogue = Dialogue()
    turn = 0
    reply = None
    active_id = ''
    microphone = source.microphone

    async def send(**fields):
        await fish.send_bytes(msgpack.packb(fields, use_bin_type=True))

    async def event():
        packet = await fish.receive()
        if packet.type != WSMsgType.BINARY:
            raise EndCall('语音服务已断开')
        data = msgpack.unpackb(packet.data, raw=False)
        if data['type'] == 'error' and not data.get('recoverable'):
            raise EndCall('语音服务暂不可用，请检查额度或音色权限')
        return data

    await send(type='session.start', language='ja',
               voice={'reference_id': os.environ.get('NICHIKA_VOICE_ID') or VOICE},
               audio={'encoding': 'pcm_s16le', 'sample_rate': SAMPLE_RATE, 'noise_cancellation': True},
               turns={'eager': False, 'interim': True},
               playback={'delay_ms': 240}, keyterms=['七草日花', 'Tonks', '普瑞赛斯'])
    initial = await asyncio.wait_for(event(), 12)
    # receive() can return synchronously when both peers have buffered data.
    await asyncio.sleep(0)
    if source.closed:
        return
    output_rate = initial.get('audio', {}).get('output_sample_rate')
    if initial['type'] != 'session.started' or output_rate not in (SAMPLE_RATE, 24000):
        raise EndCall('语音格式无法识别，请稍后再拨')
    source.ready = True
    dialogue.speech_rules = initial.get('text_rules')
    await browser.send_json({'type': 'ready', 'sampleRate': output_rate})
    last_turn = time.monotonic()

    async def clock():
        # Silence keeps the voice clock running even when a mic is muted or starved.
        deadline = time.monotonic()
        while True:
            if time.monotonic() - last_turn > 45:
                raise EndCall('已安静 45 秒，通话结束')
            pcm = bytes(FRAME) if microphone.empty() else microphone.get_nowait()
            await send(type='audio', data=pcm)
            deadline = max(deadline + .04, time.monotonic())
            await asyncio.sleep(deadline - time.monotonic())

    async def respond(text, rid, greeting):
        if source.closed:
            return
        try:
            await browser.send_json({'type': 'thinking', 'text': text})
            async with aclosing(dialogue.reply(text, phone=True, occasion=greeting)) as stream:
                async for part in stream:
                    if part['type'] == 'text':
                        await send(type='reply.text', reply_id=rid, text=part['delta'], last=False)
                    else:
                        await send(type='reply.text', reply_id=rid, text='', last=True)
                    await browser.send_json(part)
        except (ValueError, RuntimeError, OSError, aiohttp.ClientError):
            raise EndCall('日花没能收到回复，稍后再试') from None

    async def handle():
        nonlocal reply, turn, last_turn, active_id
        # A committed turn can preempt an unfinished LLM request. Fish reports
        # exactly what was spoken so subsequent answers don't assume it finished.
        active_id = 'r0'
        reply = asyncio.create_task(respond('', active_id, occasion))
        try:
            pending = asyncio.create_task(event())
            while True:
                done, _ = await asyncio.wait([pending, reply] if reply else [pending],
                                             return_when=asyncio.FIRST_COMPLETED)
                if reply in done:
                    reply.result()
                    reply = None
                if pending not in done:
                    continue
                data = pending.result()
                pending = asyncio.create_task(event())
                kind = data['type']
                if kind == 'audio':
                    await browser.send_bytes(data['data'])
                elif kind == 'turn.interim' and data.get('text'):
                    last_turn = time.monotonic()
                elif kind == 'reply.interrupted' and active_id and active_id == data.get('reply_id'):
                    # A cut may be reported twice, before and after alignment.
                    # Cancel speech now, retain the authoritative spoken prefix.
                    await cancel(reply)
                    reply = None
                    if data.get('final', True) and 'heard_text' in data:
                        dialogue.interrupt(data['heard_text'])
                        active_id = ''
                    await browser.send_json({'type': 'interrupt'})
                elif kind == 'reply.done' and active_id and active_id == data.get('reply_id'):
                    if data.get('status') == 'interrupted':
                        dialogue.interrupt(data.get('heard_text', ''))
                        await browser.send_json({'type': 'interrupt'})
                    active_id = ''
                elif kind == 'turn.committed' and data.get('kind', 'turn') == 'turn':
                    text = (data.get('text') or '').strip()
                    if not text:
                        continue
                    agent = data.get('agent') or {}
                    if active_id and agent.get('reply_id') == active_id and agent.get('state') in ('interrupted', 'pending', 'speaking'):
                        dialogue.interrupt(agent.get('heard_text', ''))
                    await cancel(reply)
                    turn += 1
                    if turn > 40:
                        raise EndCall('已达到本次通话的轮数上限')
                    last_turn = time.monotonic()
                    active_id = 'r' + str(turn)
                    await browser.send_json({'type': 'interrupt'})
                    reply = asyncio.create_task(respond(text[:500], active_id, None))
        finally:
            pending.cancel()
            if reply:
                reply.cancel()
            await asyncio.gather(*([pending, reply] if reply else [pending]), return_exceptions=True)

    await _until_first(clock(), handle())
