"""Fish Live 3 transport, one connection per accepted call. No calls while ringing."""
import asyncio
from contextlib import aclosing
import json
import os
import time
import urllib.request

import aiohttp
from aiohttp import WSMsgType
import msgpack

from .engine import CHARACTERS, Dialogue

URL = 'wss://api.fish.audio/v1/duplex/converse'
MAX_CALL = 300
IDLE_LIMIT = 45
MAX_TURNS = 40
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


class _Silence:
    """A single optional prompt after a played answer and a continuous live mic."""
    role = CHARACTERS['nichika']
    MAX_GAP = .8
    GRACE = .15
    ASR_GRACE = .8

    def __init__(self):
        self.aware = False  # Legacy clients send PCM only.
        self.available = False
        self.reset()

    def reset(self):
        self.pending = ''
        self.waiting = False
        self.followup = False
        self.cancelled = False
        self.restart()

    def restart(self):
        self.started = self.latest = self.offer_at = None
        self.frames = 0
        self.cued = False
        if self.followup:
            self.cancelled = True

    def control(self, raw):
        if len(raw) > 256:
            return False
        try:
            data = json.loads(raw)
        except ValueError:
            return False
        if not isinstance(data, dict):
            return False
        if (data.get('type') == 'presence' and data.keys() == {'type', 'muted', 'hidden'}
                and isinstance(data['muted'], bool) and isinstance(data['hidden'], bool)):
            self.aware = True
            self.available = not (data['muted'] or data['hidden'])
            if not self.available:
                self.restart()
            return True
        if (data.get('type') == 'played' and data.keys() == {'type', 'replyId'}
                and isinstance(data['replyId'], str)):
            if self.pending and self.pending == data['replyId'] and not self.cancelled:
                # An acknowledgement is single-use. Never re-arm on our own follow-up.
                wait = not self.followup
                self.reset()
                self.waiting = wait
            return True
        return False

    def frame(self, now):
        # Called only for real browser packets, never for clock()'s zero padding.
        if not self.available or not (self.waiting or self.followup):
            return
        if self.latest is not None and now - self.latest > self.MAX_GAP:
            self.restart()
        if self.started is None:
            self.started = now
        self.latest = now
        self.frames += 1

    def poll(self, now, *, scheduler=None):
        if self.latest is not None and now - self.latest > self.MAX_GAP:
            self.restart()
        if self.cancelled:
            return 'cancel'
        if not self.waiting or self.started is None:
            return
        # A few packets trickling through a broken connection are not silence.
        elapsed = min(now - self.started, self.frames * .04)
        if elapsed >= self.role.followup_seconds:
            # Do not bill a prompt when speech is already in flight.
            clock = now if scheduler is None else scheduler
            if self.offer_at is None:
                self.offer_at = clock + self.GRACE
            if clock < self.offer_at:
                return
            self.offer_at = None
            self.waiting = False
            self.followup = True
            return 'ask'
        if elapsed >= self.role.quiet_seconds and not self.cued:
            self.cued = True
            return 'quiet'


class _Playback:
    """Fish PCM is untagged. After a cut, wait for the next reply's audio boundary."""

    def __init__(self, rate):
        self.rate = rate
        self.position = 0
        self.fenced = False
        self.has_audio = False
        self.preroll = bytearray()

    def reset(self, *, interrupted=False):
        self.has_audio = False
        self.fenced |= interrupted
        self.preroll.clear()

    def packet(self, event, active_id, cut):
        raw = event.get('data', b'')
        self.position += len(raw)
        rid = event.get('reply_id')
        if cut or (rid and rid != active_id):
            return b''
        if event['type'] == 'reply.started':
            if not self.fenced or not active_id or rid != active_id:
                return b''
            # If the first syllable is in a PCM block preceding the boundary
            # event, replay only the samples at/after its session timestamp.
            at = event.get('at_ms')
            if type(at) in (int, float) and 0 <= at <= MAX_CALL * 1000:
                count = self.position - int(at * self.rate / 1000) * 2
                if 0 < count <= len(self.preroll):
                    raw = bytes(self.preroll[-count:])
        elif self.fenced and not rid:
            if active_id:
                self.preroll.extend(raw)
                del self.preroll[:-int(self.rate * .24) * 2]
            return b''
        self.fenced = False
        self.preroll.clear()
        # Forward interior pauses and natural backchannels. Drop continuous
        # silence between utterances so Web Audio can finish draining.
        if not self.has_audio and not raw.strip(b'\0'):
            return b''
        self.has_audio = bool(active_id)
        return raw


class _BrowserInput:
    """A single reader from the moment of authorization through hangup."""
    def __init__(self, browser):
        self.browser = browser
        self.ready = False
        self.silence = _Silence()
        self.closed = False
        self.microphone = asyncio.Queue(maxsize=6)

    async def listen(self):
        try:
            async for packet in self.browser:
                if packet.type == WSMsgType.TEXT and self.ready and self.silence.control(packet.data):
                    continue
                if packet.type != WSMsgType.BINARY or len(packet.data) != FRAME:
                    break
                if not self.ready:
                    continue
                self.silence.frame(time.monotonic())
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


async def converse(browser, key, occasion, character='nichika', *, call_deadline=None):
    if call_deadline is None:
        call_deadline = time.monotonic() + MAX_CALL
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
                    await bridge(source, fish, occasion, character, call_deadline=call_deadline)

    # A browser can close during DNS/TLS, before session.started, or mid-reply.
    await _until_first(source.listen(), dial())


async def bridge(source, fish, occasion, character, *, call_deadline=None):
    if call_deadline is None:
        call_deadline = time.monotonic() + MAX_CALL
    browser = source.browser
    dialogue = Dialogue(character)
    role = dialogue.character
    silence = source.silence
    silence.role = role  # The ticket selects the role before any presence/PCM is accepted.
    voice_id = model_id = ''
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
               voice={'reference_id': os.environ.get(role.voice_env, '').strip() or role.default_voice},
               audio={'encoding': 'pcm_s16le', 'sample_rate': SAMPLE_RATE, 'noise_cancellation': True},
               turns={'eager': False, 'interim': True, 'backchannel': True, 'speech_started': True},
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
    await browser.send_json({'type': 'ready', 'sampleRate': output_rate, 'silenceAware': True})
    last_turn = time.monotonic()

    async def clock():
        # Silence keeps the voice clock running even when a mic is muted or starved.
        deadline = time.monotonic()
        while True:
            if time.monotonic() - last_turn >= IDLE_LIMIT:
                raise EndCall('已安静 45 秒，通话结束')
            pcm = bytes(FRAME) if microphone.empty() else microphone.get_nowait()
            await send(type='audio', data=pcm)
            deadline = max(deadline + .04, time.monotonic())
            await asyncio.sleep(deadline - time.monotonic())

    async def respond(text, rid, greeting=None, *, followup=False):
        nonlocal voice_id, model_id
        if source.closed or (followup and silence.cancelled):
            return
        try:
            await browser.send_json({'type': 'thinking', 'text': text, 'followup': followup})
            model_id = rid
            async with aclosing(dialogue.reply(text, phone=True, occasion=greeting,
                                               followup=followup)) as stream:
                async for part in stream:
                    if followup:
                        # Keep this one short line cancellable until its full text
                        # validates. Never leave a half-written optional reply upstream.
                        if silence.cancelled:
                            return
                        if part['type'] == 'text':
                            continue
                        voice_id = rid
                        await send(type='reply.text', reply_id=rid, text=part['text'], last=True)
                        await browser.send_json({'type': 'text', 'delta': part['text']})
                    elif part['type'] == 'text':
                        voice_id = rid
                        await send(type='reply.text', reply_id=rid, text=part['delta'], last=False)
                    else:
                        await send(type='reply.text', reply_id=rid, text='', last=True)
                    await browser.send_json(part)
        except (ValueError, RuntimeError, OSError, aiohttp.ClientError):
            if followup:
                # Failure of an optional question shouldn't end a healthy call.
                silence.cancelled = True
                return
            raise EndCall('暂时没有收到回复，稍后再试') from None

    async def handle():
        nonlocal last_turn
        loop = asyncio.get_running_loop()
        turn = 0
        sounds: dict[str | None, float] = {}
        listening = cut = False
        heard_prefix = ''
        active_id = 'r0'
        output = _Playback(output_rate)
        reply = asyncio.create_task(respond('', active_id, occasion))
        pending = asyncio.create_task(event())

        async def stop_output(*, cancel_voice=False):
            nonlocal active_id, reply, cut
            if cut:
                return
            cut = True
            output.reset(interrupted=True)
            await cancel(reply)
            reply = None
            if cancel_voice and active_id and active_id == voice_id:
                await send(type='reply.cancel', reply_id=active_id)
            # Freeze the ID until alignment arrives or a new turn takes over.
            # An interim transcript tells us to stop, not what the caller heard.
            active_id = active_id or silence.pending
            silence.reset()
            await browser.send_json({'type': 'interrupt'})

        try:
            while True:
                done, _ = await asyncio.wait([pending, reply] if reply else [pending],
                                             timeout=.2, return_when=asyncio.FIRST_COMPLETED)
                if reply in done:
                    reply.result()
                    reply = None

                if pending in done:
                    data = pending.result()
                    pending = asyncio.create_task(event())
                    kind = data['type']
                    # VAD arrives before the transcript. A cough or echo can
                    # open this gate too: never barge in or renew idle time on VAD.
                    sound = data.get('turn_id')
                    if kind == 'turn.speech_started':
                        sounds[sound] = float('inf')
                        silence.offer_at = None
                    elif kind == 'turn.speech_ended':
                        # The acoustic boundary can precede even the first ASR
                        # text. Hold this turn briefly, until classified or timed out.
                        until = loop.time() + silence.ASR_GRACE
                        for key in sounds:
                            if sound is None or key in (sound, None):
                                sounds[key] = min(sounds[key], until)
                    elif kind in ('turn.committed', 'turn.dropped', 'turn.backchannel'):
                        if sound is None:
                            sounds.clear()
                        else:
                            sounds.pop(sound, None)
                            sounds.pop(None, None)

                    if kind in ('audio', 'reply.started'):
                        speaking = active_id if active_id == voice_id else ''
                        pcm = output.packet(data, speaking, cut or silence.cancelled)
                        if pcm:
                            if not speaking:
                                # A natural acknowledgement is audible too.
                                silence.restart()
                            await browser.send_bytes(pcm)
                    elif kind == 'turn.interim' and (data.get('text') or '').strip():
                        last_turn = time.monotonic()
                        if silence.followup or (silence.aware and silence.pending):
                            await stop_output(cancel_voice=silence.followup)
                        else:
                            silence.restart()
                        if not listening and silence.aware:
                            await browser.send_json({'type': 'listening'})
                        listening = True
                    elif kind in ('reply.interrupted', 'reply.done') and active_id == data.get('reply_id'):
                        if (kind == 'reply.interrupted' or cut or silence.cancelled
                                or data.get('status', 'completed') != 'completed'):
                            await stop_output()
                            if data.get('final', True) and data.get('heard_text'):
                                heard_prefix = data['heard_text']
                        else:
                            # TTS is done. Playback may still be queued in Web Audio.
                            # A short greeting can finish before presence reaches us.
                            if output.has_audio:
                                silence.pending = active_id
                            else:
                                # A completed synthesis can deliver no audible PCM.
                                # Keep only the caller's question in that case.
                                if active_id == model_id:
                                    dialogue.interrupt('')
                                silence.reset()
                            output.reset()
                            await browser.send_json({'type': 'playback_end', 'replyId': active_id})
                            active_id = ''
                    elif kind in ('turn.committed', 'turn.dropped', 'turn.backchannel'):
                        text = (data.get('text') or '').strip()
                        if kind != 'turn.committed' or data.get('kind', 'turn') != 'turn' or not text:
                            # No valid question followed the partial transcript.
                            # Preserve eligibility only if playback was acknowledged.
                            if listening:
                                listening = False
                                silence.restart()
                                if silence.aware:
                                    await browser.send_json({'type': 'listening_end'})
                            continue

                        rid = active_id or (silence.pending if silence.aware else '')
                        if rid and not cut:
                            await stop_output(cancel_voice=silence.followup)
                        else:
                            await cancel(reply)
                            silence.reset()
                            await browser.send_json({'type': 'interrupt'})
                        if rid and rid == model_id:
                            agent = data.get('agent') or {}
                            if not heard_prefix and agent.get('reply_id') == rid:
                                heard_prefix = agent.get('heard_text', '')
                            dialogue.interrupt(heard_prefix)
                        heard_prefix = ''
                        listening = cut = False
                        turn += 1
                        if turn > MAX_TURNS:
                            raise EndCall('已达到本次通话的轮数上限')
                        last_turn = time.monotonic()
                        active_id = 'r' + str(turn)
                        reply = asyncio.create_task(respond(text[:500], active_id))

                # Let the next receive consume a queued packet before charging
                # a proactive turn, even if a tick/audio frame preceded speech.
                if silence.offer_at is not None:
                    await asyncio.sleep(0)
                    if pending.done():
                        continue
                now = time.monotonic()
                scheduler = loop.time()
                if sounds:
                    sounds = {key: until for key, until in sounds.items() if until > scheduler}
                if listening or (sounds and silence.waiting):
                    continue
                action = silence.poll(now, scheduler=scheduler)
                if action == 'cancel':
                    await stop_output(cancel_voice=True)
                elif action == 'quiet':
                    await browser.send_json({'type': 'quiet'})
                elif action == 'ask':
                    expires = min(call_deadline, last_turn + IDLE_LIMIT)
                    if (source.closed or reply or active_id or turn >= MAX_TURNS or now >= expires - 5):
                        silence.reset()
                        continue
                    turn += 1  # Shares the original limit, never extends the idle deadline.
                    active_id = 'r' + str(turn)
                    reply = asyncio.create_task(respond('', active_id, followup=True))
        finally:
            pending.cancel()
            if reply:
                reply.cancel()
            await asyncio.gather(*([pending, reply] if reply else [pending]), return_exceptions=True)

    await _until_first(clock(), handle())
