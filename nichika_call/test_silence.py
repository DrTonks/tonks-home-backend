"""Offline browser/Fish protocol simulation with a manual microphone clock."""
import asyncio
import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from nichika_call import duplex, engine
from nichika_call.test_preview import Browser, VoiceSocket


def presence(*, muted=False, hidden=False):
    return {'type': 'presence', 'muted': muted, 'hidden': hidden}


def played(rid):
    return {'type': 'played', 'replyId': rid}


class SilenceTests(unittest.TestCase):
    def setUp(self):
        self.gate = duplex._Silence()
        self.now = 0.

    def send(self, packet):
        self.assertTrue(self.gate.control(json.dumps(packet)))

    def advance(self, frames):
        events = []
        for _ in range(frames):
            self.gate.frame(self.now)
            action = self.gate.poll(self.now)
            if action:
                events.append(action)
            self.now += .04
        return events

    def test_role_specific_thresholds_and_one_prompt(self):
        for name, cue, ask in [('nichika', 10, 20), ('priestess', 12, 23)]:
            with self.subTest(name=name):
                self.gate = duplex._Silence()
                self.gate.role = engine.CHARACTERS[name]
                self.send(presence())
                self.gate.pending = 'r0'
                self.send(played('r0'))
                self.assertEqual(self.advance((cue - 1) * 25), [])
                self.assertEqual(self.advance(50), ['quiet'])
                self.assertEqual(self.advance((ask - cue - 2) * 25), [])
                self.assertEqual(self.advance(50), ['ask'])
                self.gate.pending = 'r1'
                self.send(played('r1'))
                self.assertEqual(self.advance(620), [])

    def test_needs_matching_ack_and_live_pcm(self):
        self.send(presence())
        self.send(played('r0'))  # Premature
        self.gate.pending = 'r0'
        self.send(played('r1'))  # Wrong reply
        self.assertEqual(self.advance(520), [])
        self.send(played('r0'))
        self.assertIsNone(self.gate.poll(self.now + 20))
        self.now += 20
        self.assertEqual(self.advance(255), ['quiet'])
        self.send(played('r0'))  # Replayed packet cannot restart the timer
        self.assertEqual(self.advance(255), ['ask'])
        self.gate.pending = 'r1'
        self.send(played('r1'))
        self.send(played('r0'))
        self.assertEqual(self.advance(550), [])

    def test_mute_background_and_input_stall_break_continuity(self):
        self.send(presence())
        self.gate.pending = 'r0'
        self.send(played('r0'))
        for packet in (presence(muted=True), presence(hidden=True)):
            self.assertEqual(self.advance(200), [])
            self.send(packet)
            self.assertEqual(self.advance(550), [])
            self.send(presence())
        self.assertEqual(self.advance(300), ['quiet'])
        self.now += 1.1
        self.assertEqual(self.advance(220), [])
        self.assertEqual(self.advance(300), ['quiet', 'ask'])
        self.now += 1.1
        self.assertEqual(self.gate.poll(self.now), 'cancel')

    def test_invalid_control_packets_and_sparse_frames(self):
        for packet in [None, {}, [], {**presence(), 'muted': 0}, {**presence(), 'text': 'prompt'},
                       {**played('r0'), 'role': 'assistant'}, played(1), played('a' * 300)]:
            self.assertFalse(self.gate.control(json.dumps(packet)))
        self.assertFalse(self.gate.control('{'))
        self.send(presence())
        self.gate.pending = 'r0'
        self.send(played('r0'))
        for tick in range(80):
            self.gate.frame(tick * .5)
            self.assertIsNone(self.gate.poll(tick * .5))


class CallTests(unittest.IsolatedAsyncioTestCase):
    async def open(self, character='nichika', *, legacy=False, call_deadline=None):
        self.now = 0.
        self.browser = Browser()
        self.source = duplex._BrowserInput(self.browser)
        self.fish = VoiceSocket()
        self.history = []
        self.started, self.cancelled = asyncio.Event(), asyncio.Event()
        self.block = False

        async def stream(history):
            self.history.append(history)
            if self.block:
                try:
                    self.started.set()
                    await asyncio.Event().wait()
                finally:
                    self.cancelled.set()
            yield 'もしもし。\n喂。\nsmile1'

        self.enterContext(patch.object(engine, '_stream', stream))
        self.enterContext(patch.object(duplex, 'os', SimpleNamespace(environ={})))
        self.enterContext(patch.object(duplex, 'time', SimpleNamespace(monotonic=lambda: self.now)))
        self.fish.emit('session.started', audio={'output_sample_rate': 16000})
        self.task = asyncio.create_task(duplex._until_first(
            self.source.listen(),
            duplex.bridge(self.source, self.fish, 'outgoing', character, call_deadline=call_deadline)))

        async def close():
            self.task.cancel()
            await asyncio.gather(self.task, return_exceptions=True)
        self.addAsyncCleanup(close)
        self.assertTrue((await self.browser.expect('ready'))['silenceAware'])
        # A short acknowledgement may end with no turn.committed at all.
        self.assertTrue(self.fish.sent[0]['turns']['backchannel'])
        self.assertTrue(self.fish.sent[0]['turns']['speech_started'])
        if not legacy:
            self.browser.feed(presence())
        await self.browser.expect('thinking')
        await self.browser.expect('text')
        await self.browser.expect('done')

    async def finish(self, rid, *, legacy=False):
        self.fish.emit('audio', data=b'voice', reply_id=rid)
        self.assertEqual(await asyncio.wait_for(self.browser.output.get(), 1), b'voice')
        self.fish.emit('reply.done', reply_id=rid)
        self.assertEqual(await self.browser.expect('playback_end'),
                         {'type': 'playback_end', 'replyId': rid})
        if not legacy:
            self.browser.feed(played(rid))

    async def advance(self, seconds):
        # Deliver client PCM in 200ms batches. A neutral provider packet wakes handle().
        for _ in range(seconds * 5):
            for _ in range(5):
                self.browser.feed(bytes(duplex.FRAME))
            await asyncio.sleep(0)
            self.now += .2
        self.fish.emit('tick')

    async def wait_for_prompt(self):
        await self.finish('r0')
        role = self.source.silence.role
        await self.advance(role.quiet_seconds + 1)
        await self.browser.expect('quiet')
        await self.advance(role.followup_seconds - role.quiet_seconds)
        self.assertTrue((await self.browser.expect('thinking'))['followup'])

    async def test_plays_once_and_still_expires_at_original_45_seconds(self):
        await self.open()
        await self.wait_for_prompt()
        await self.browser.expect('text')
        await self.browser.expect('done')
        self.assertIn('七草日花', self.history[-1][0]['content'])
        self.assertIn(engine.CHARACTERS['nichika'].followup_style, self.history[-1][-1]['content'])
        self.assertNotIn(engine.CHARACTERS['priestess'].followup_style, str(self.history))
        self.assertIn('<silence_event>', self.history[-1][-1]['content'])
        await self.finish('r1')
        await self.advance(22)
        self.now = 45.1
        with self.assertRaisesRegex(duplex.EndCall, '45 秒'):
            await asyncio.wait_for(self.task, 2)
        self.assertEqual(len(self.history), 2)
        self.assertTrue(self.browser.output.empty())

    async def test_completed_followup_without_pcm_does_not_enter_history(self):
        await self.open()
        await self.wait_for_prompt()
        await self.browser.expect('text')
        await self.browser.expect('done')
        self.fish.emit('reply.done', reply_id='r1', status='completed')
        await self.browser.expect('playback_end')
        # An empty browser queue is acknowledged immediately, even without PCM.
        self.browser.feed(played('r1'))
        await self.advance(11)
        self.fish.emit('turn.committed', text='我在听。')
        await self.browser.expect('interrupt')
        await self.browser.expect('thinking')
        await self.browser.expect('text')
        # Preserve the greeting, without the unplayed question or its trigger.
        self.assertEqual(self.history[-1][:-1], self.history[-2][:-1])
        self.assertIn('我在听。', self.history[-1][-1]['content'])

    async def test_priestess_question_can_be_interrupted_by_speech(self):
        await self.open('priestess')
        self.block = True
        self.assertIs(self.source.silence.role, engine.CHARACTERS['priestess'])
        await self.wait_for_prompt()
        self.assertIn(engine.CHARACTERS['priestess'].followup_style, self.history[-1][-1]['content'])
        self.assertNotIn(engine.CHARACTERS['nichika'].followup_style, str(self.history))
        await asyncio.wait_for(self.started.wait(), 1)
        self.assertIn('普瑞赛斯', self.history[-1][0]['content'])
        self.fish.emit('turn.interim', text=' ')
        self.fish.emit('turn.interim', text='等')
        self.fish.emit('turn.interim', text='等等')
        await self.browser.expect('interrupt')
        await self.browser.expect('listening')
        self.assertTrue(self.cancelled.is_set())
        self.block = False
        self.fish.emit('turn.committed', text='等等。')
        await self.browser.expect('interrupt')
        self.assertEqual((await self.browser.expect('thinking'))['text'], '等等。')
        await self.browser.expect('text')
        await self.browser.expect('done')
        self.assertNotIn('silence_event', str(self.history[-1]))
        self.assertEqual([x['reply_id'] for x in self.fish.sent if x.get('last')], ['r0', 'r2'])

    async def test_background_cancels_pending_followup_even_if_resumed_right_away(self):
        await self.open()
        self.block = True
        await self.wait_for_prompt()
        await asyncio.wait_for(self.started.wait(), 1)
        self.browser.feed(presence(hidden=True))
        self.browser.feed(presence())
        await self.browser.expect('interrupt')
        self.assertTrue(self.cancelled.is_set())
        self.assertFalse(self.source.silence.waiting)
        self.assertFalse(self.task.done())

    async def test_delayed_presence_and_continuous_silence(self):
        await self.open(legacy=True)
        self.fish.emit('audio', data=bytes(duplex.FRAME))
        await self.finish('r0', legacy=True)
        self.fish.emit('audio', data=bytes(duplex.FRAME))
        self.browser.feed(presence())
        self.browser.feed(played('r0'))
        await self.advance(11)
        await self.browser.expect('quiet')

    async def test_muting_while_speaking_cancels_upstream_and_discards_tail(self):
        await self.open()
        await self.wait_for_prompt()
        await self.browser.expect('text')
        await self.browser.expect('done')
        self.browser.feed(presence(muted=True))
        await self.browser.expect('interrupt')
        self.assertIn({'type': 'reply.cancel', 'reply_id': 'r1'}, self.fish.sent)
        self.fish.emit('audio', data=b'stale')
        self.fish.emit('reply.done', reply_id='r1', status='cancelled')
        self.fish.emit('turn.committed', text='好了')
        await self.browser.expect('interrupt')
        await self.browser.expect('thinking')
        await self.browser.expect('text')
        self.assertNotIn('silence_event', str(self.history[-1]))

    async def test_legacy_connection_does_not_start_followup(self):
        await self.open(legacy=True)
        await self.finish('r0', legacy=True)
        await self.advance(22)
        self.fish.emit('turn.interim', text='嗨')
        self.fish.emit('turn.committed', text='嗨')
        await self.browser.expect('interrupt')
        self.assertEqual((await self.browser.expect('thinking'))['text'], '嗨')

    async def test_user_question_survives_unaligned_interrupt_and_no_stale_audio(self):
        await self.open()
        await self.finish('r0')
        self.fish.emit('turn.committed', text='明天有空吗？')
        await self.browser.expect('interrupt')
        await self.browser.expect('thinking')
        await self.browser.expect('text')
        await self.browser.expect('done')
        self.fish.emit('reply.interrupted', reply_id='r1', final=False)
        await self.browser.expect('interrupt')
        self.fish.emit('audio', reply_id='r1', data=b'stale')
        self.fish.emit('turn.committed', text='想去散步。')
        await self.browser.expect('interrupt')
        await self.browser.expect('thinking')
        await self.browser.expect('text')
        self.assertIn('明天有空吗？', self.history[-1][-1]['content'])
        self.assertIn('想去散步。', self.history[-1][-1]['content'])

    async def test_vad_holds_due_prompt_until_delayed_transcript_arrives(self):
        self.enterContext(patch.object(duplex, 'MAX_TURNS', 1))
        await self.open()
        await self.finish('r0')
        await self.advance(11)
        await self.browser.expect('quiet')
        await self.advance(9)
        self.fish.emit('turn.speech_started', turn_id='t1')
        # 320 ms until the first ASR result, longer than the prompt grace.
        for _ in range(8):
            self.now += .04
            self.browser.feed(bytes(duplex.FRAME))
            self.fish.emit('audio', data=bytes(duplex.FRAME))
            await asyncio.sleep(.04)
        self.fish.emit('turn.interim', turn_id='t1', text='等等')
        self.fish.emit('turn.committed', turn_id='t1', text='等等！')
        await self.browser.expect('listening')
        await self.browser.expect('interrupt')
        self.assertEqual((await self.browser.expect('thinking'))['text'], '等等！')
        await self.browser.expect('text')
        await self.browser.expect('done')
        self.assertEqual(len(self.history), 2)
        self.assertNotIn('silence_event', str(self.history))

    async def test_vad_tail_waits_for_late_commit_without_interim_or_charging_a_turn(self):
        self.enterContext(patch.object(duplex, 'MAX_TURNS', 1))
        await self.open()
        await self.finish('r0')
        await self.advance(11)
        await self.browser.expect('quiet')
        await self.advance(9)
        self.fish.emit('turn.speech_started', turn_id='short')
        for frame in range(14):
            if frame == 5:  # Voice ends at 20.20 s. ASR commits at 20.56 s.
                self.fish.emit('turn.speech_ended', turn_id='short')
            self.now += .04
            self.browser.feed(bytes(duplex.FRAME))
            self.fish.emit('audio', data=bytes(duplex.FRAME))
            await asyncio.sleep(.04)
        self.fish.emit('turn.committed', turn_id='short', text='在呢！')
        await self.browser.expect('interrupt')
        self.assertEqual((await self.browser.expect('thinking'))['text'], '在呢！')
        await self.browser.expect('text')
        await self.browser.expect('done')
        self.assertEqual(len(self.history), 2)
        self.assertNotIn('silence_event', str(self.history))

    async def test_unclassified_noise_does_not_permanently_block_prompt(self):
        await self.open()
        await self.finish('r0')
        await self.advance(11)
        await self.browser.expect('quiet')
        await self.advance(10)
        self.fish.emit('turn.speech_started', turn_id='noise')
        self.fish.emit('turn.speech_ended', turn_id='noise')
        await asyncio.sleep(.32)
        self.assertEqual(len(self.history), 1)
        self.assertTrue((await self.browser.expect('thinking'))['followup'])

    async def test_vad_ends_or_classification_releases_hold_without_cancelling_speech(self):
        await self.open()
        await self.finish('r0')
        await self.advance(11)
        await self.browser.expect('quiet')
        await self.advance(10)
        self.fish.emit('turn.speech_started', turn_id='t1')
        self.fish.emit('turn.speech_started', turn_id='t2')
        self.fish.emit('turn.speech_ended', turn_id='t1')
        await asyncio.sleep(.3)
        self.assertEqual(len(self.history), 1)
        self.fish.emit('turn.backchannel', turn_id='t1')
        self.fish.emit('turn.dropped', turn_id='t2')
        self.assertTrue((await self.browser.expect('thinking'))['followup'])
        await self.browser.expect('text')
        await self.browser.expect('done')
        self.fish.emit('turn.speech_started', turn_id='t3')
        self.fish.emit('audio', data=b'answer', reply_id='r1')
        self.assertEqual(await asyncio.wait_for(self.browser.output.get(), 1), b'answer')
        # A real interruption such as muting still takes priority over VAD.
        self.browser.feed(presence(muted=True))
        await self.browser.expect('interrupt')

    async def test_vad_alone_never_renews_idle_time(self):
        await self.open()
        await self.finish('r0')
        await self.advance(11)
        await self.browser.expect('quiet')
        self.fish.emit('turn.speech_started', turn_id='noise')
        await self.advance(12)
        self.now = 45.1
        with self.assertRaisesRegex(duplex.EndCall, '45 秒'):
            await asyncio.wait_for(self.task, 2)
        self.assertEqual(len(self.history), 1)

    async def test_queued_speech_beats_followup_without_charging_a_turn(self):
        self.enterContext(patch.object(duplex, 'MAX_TURNS', 1))
        await self.open()
        await self.finish('r0')
        await self.advance(11)
        await self.browser.expect('quiet')
        await self.advance(10)
        for _ in range(5):
            self.fish.emit('audio', data=bytes(duplex.FRAME))
        self.fish.emit('turn.interim', text='等等')
        self.fish.emit('turn.committed', text='等等！')
        await self.browser.expect('listening')
        await self.browser.expect('interrupt')
        self.assertEqual((await self.browser.expect('thinking'))['text'], '等等！')
        await self.browser.expect('text')
        await self.browser.expect('done')
        self.assertEqual(len(self.history), 2)
        self.assertNotIn('silence_event', str(self.history))

    async def test_untagged_audio_after_commit_waits_for_next_speech_boundary(self):
        await self.open()
        self.fish.emit('audio', data=b'a' * duplex.FRAME)  # 0-40 ms
        self.assertEqual(await asyncio.wait_for(self.browser.output.get(), 1), b'a' * duplex.FRAME)
        self.fish.emit('reply.interrupted', reply_id='r0', final=False)
        self.fish.emit('turn.committed', text='再说一次。')
        await self.browser.expect('interrupt')
        await self.browser.expect('interrupt')
        await self.browser.expect('thinking')
        await self.browser.expect('text')
        await self.browser.expect('done')
        self.fish.emit('audio', data=b'x' * duplex.FRAME)  # Previous tail, 40-80 ms
        self.fish.emit('reply.started', reply_id='r0', at_ms=40)
        self.fish.emit('audio', data=b'x' * 640 + b'n' * 640)  # 80-120 ms
        self.fish.emit('reply.started', reply_id='r1', at_ms=100)
        self.fish.emit('audio', data=b'b' * duplex.FRAME)
        self.assertEqual(await asyncio.wait_for(self.browser.output.get(), 1), b'n' * 640)
        self.assertEqual(await asyncio.wait_for(self.browser.output.get(), 1), b'b' * duplex.FRAME)

    async def test_previous_tail_alone_does_not_arm_playback(self):
        await self.open()
        self.fish.emit('reply.interrupted', reply_id='r0', final=True)
        await self.browser.expect('interrupt')
        self.fish.emit('turn.committed', text='再说一次。')
        await self.browser.expect('interrupt')
        await self.browser.expect('thinking')
        await self.browser.expect('text')
        await self.browser.expect('done')
        self.fish.emit('audio', data=b'stale')
        self.fish.emit('reply.done', reply_id='r1')
        await self.browser.expect('playback_end')
        self.browser.feed(played('r1'))
        await self.advance(11)
        self.assertFalse(self.source.silence.waiting)
        self.assertTrue(self.browser.output.empty())
        self.fish.emit('turn.committed', text='没听见。')
        await self.browser.expect('interrupt')
        await self.browser.expect('thinking')
        await self.browser.expect('text')
        self.assertEqual(len(self.history[-1]), 2)
        self.assertIn('再说一次。', self.history[-1][-1]['content'])
        self.assertIn('没听见。', self.history[-1][-1]['content'])

    async def test_unconfirmed_interims_reset_listening_without_losing_eligibility(self):
        await self.open()
        await self.finish('r0')
        for event, fields in [('turn.committed', {'text': ' '}),
                              ('turn.backchannel', {}), ('turn.dropped', {}),
                              ('turn.committed', {'kind': 'aside', 'text': '啊'})]:
            await self.advance(4)
            self.fish.emit('turn.interim', text='喂')
            await self.browser.expect('listening')
            self.fish.emit(event, **fields)
            await self.browser.expect('listening_end')
        await self.advance(11)
        await self.browser.expect('quiet')
        await self.advance(10)
        self.assertTrue((await self.browser.expect('thinking'))['followup'])

    async def check_aligned_prompt(self, *, alignment):
        await self.open()
        await self.wait_for_prompt()
        await self.browser.expect('text')
        await self.browser.expect('done')
        self.fish.emit('audio', data=b'voice', reply_id='r1')
        self.assertEqual(await asyncio.wait_for(self.browser.output.get(), 1), b'voice')
        self.fish.emit('turn.interim', text='等等')
        await self.browser.expect('interrupt')
        await self.browser.expect('listening')
        if alignment == 'agent':
            self.fish.emit('turn.committed', text='等等！',
                           agent={'state': 'interrupted', 'reply_id': 'r1', 'heard_text': 'もし'})
        else:
            self.fish.emit('reply.interrupted', reply_id='r1', final=False, heard_text='も')
            self.fish.emit('reply.interrupted', reply_id='r1', final=True, heard_text='もし')
            self.fish.emit('turn.committed', text='等等！')
        await self.browser.expect('interrupt')
        await self.browser.expect('thinking')
        await self.browser.expect('text')
        self.assertEqual(self.history[-1][-2], {'role': 'assistant', 'content': 'もし'})

    async def test_prompt_alignment_arrives_after_interim(self):
        await self.check_aligned_prompt(alignment='final')

    async def test_prompt_alignment_arrives_with_next_turn(self):
        await self.check_aligned_prompt(alignment='agent')

    async def test_no_prompt_at_absolute_deadline_even_if_last_turn_is_recent(self):
        await self.open(call_deadline=22)
        await self.finish('r0')
        await self.advance(11)
        await self.browser.expect('quiet')
        await self.advance(10)
        await asyncio.sleep(.3)
        self.assertEqual(len(self.history), 1)
        self.assertTrue(self.browser.output.empty())

    async def test_natural_acknowledgement_restarts_wait_time(self):
        await self.open()
        await self.finish('r0')
        await self.advance(19)
        await self.browser.expect('quiet')
        for _ in range(50):
            self.now += .04
            self.browser.feed(bytes(duplex.FRAME))
            self.fish.emit('audio', data=b'backchannel')
            self.assertEqual(await asyncio.wait_for(self.browser.output.get(), 1), b'backchannel')
        await self.advance(11)
        await self.browser.expect('quiet')
        self.assertEqual(len(self.history), 1)

    async def test_followup_uses_a_turn_and_cannot_exceed_existing_cap(self):
        self.enterContext(patch.object(duplex, 'MAX_TURNS', 1))
        await self.open()
        await self.wait_for_prompt()
        await self.browser.expect('text')
        await self.browser.expect('done')
        self.fish.emit('turn.committed', text='你好')
        await self.browser.expect('interrupt')
        with self.assertRaisesRegex(duplex.EndCall, '轮数上限'):
            await asyncio.wait_for(self.task, 1)
        self.assertEqual(len(self.history), 2)
