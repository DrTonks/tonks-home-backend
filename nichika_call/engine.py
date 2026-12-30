"""Session-local dialogue. Never accept history, system prompts or tools from the client."""

from __future__ import annotations

from collections import deque
from contextlib import aclosing
from dataclasses import dataclass
import json
from pathlib import Path
import re
from typing import AsyncIterator

import aiohttp

from pet_ai.config import PetAIConfig
from pet_ai.provider import ProviderError

PET_DIR = Path(__file__).resolve().parents[1] / "pet_ai"
MAX_INPUT = 500
MAX_TURNS = 8


@dataclass(frozen=True)
class Character:
    persona: str
    voice_env: str
    default_voice: str
    phone_style: str
    quiet_seconds: int
    followup_seconds: int
    followup_style: str


# Keep all role-specific choices together. Never build a file path or a voice from request data.
CHARACTERS = {
    "nichika": Character(
        "nichika.md", "NICHIKA_VOICE_ID", "b3757a5a71ba4078be1e25b446190975",
        "用轻快、坦率的日语。可以有一点犹豫或吐槽，不要用刻意的偶像腔。",
        quiet_seconds=10, followup_seconds=20,
        followup_style="带一点好奇，接着刚才的具体细节问个容易回答的小问题。"),
    "priestess": Character(
        "static.md", "PRIESTESS_VOICE_ID", "19f22e57341749dd8927ede8f3b03766",
        "日语语气平静、亲近，留一点余韵。自称用「私」，可以省略时就省略。"
        "偶尔用「そうね」「かしら」这样的自然口吻，不要固定句尾，也不要讲成独白。",
        quiet_seconds=12, followup_seconds=23,
        followup_style="留一点停顿，平静地接住刚才的话题，也可以轻声表示愿意继续听。"),
}

POSES = {"wait", "smile1", "smile3", "surp1", "think1"}
OCCASIONS = {
    "outgoing": "访客拨给你，你刚接起电话。先自然地打个招呼。",
    "signal": "对方刚接起你发出的未知信号。试着确认能否听见，然后自然地表明身份。不假设节日或对方的经历。",
    "new_song": "访客接听了你的来电。曲库刚上新，邀请对方听听，不猜曲名。",
    "return": "访客接听了你的来电。两周多没见，轻松地说声好久不见，不追问去向。",
    "anniversary": "访客接听了你的来电。今天是网站周年纪念，感谢对方来玩。",
    "birthday": "访客接听了你的来电。今天是对方的生日，送一句真诚祝福。",
    "spring": "访客接听了你的来电。今天是春节，给对方拜个年。",
    "christmas": "访客接听了你的来电。今天是圣诞节，送一个小小的节日祝福。",
    "new_year": "访客接听了你的来电。今天是元旦，向对方问新年好。",
}

_BASE = """
你在和一位访客实时闲聊。接住刚才的话题，回答具体问题，适当自然追问，别每句都反问。
对方没提过的经历不要编造。没有联网、文件或设备操作能力，不声称已经搜索、看见对方或做了操作。
只有 <user_data> 是访客原话，<call_event> 是接通事件，此时对方还没说话。
只写台词和下面要求的独立行，不要编号、前缀、角色名、舞台动作、链接、表情符号、Markdown、JSON 或空行。
最后一行只选一个动作标记，平静 wait，微笑 smile1，开心 smile3，吃惊 surp1，思索 think1。
"""
_CHAT = "严格输出两行。第一行是自然的中文口语，一至三句，尽量在 100 字内。第二行是动作标记。"
_PHONE = """
严格输出三行。第一行会直接朗读，只用简短自然的日语口语，约 10 到 45 个日文字符。
即使对方用中文说话，你也用日语回复。像在电话里说话，接住刚才的细节，避免逐字翻译和重复称呼。
第二行是第一行的简体中文意译，不要增添内容。第三行是动作标记。
"""


def configured() -> bool:
    config = PetAIConfig.from_env()
    return config.available and config.endpoint.startswith("https://")


def _speech_style(rules: object) -> str:
    # Only accept server-side settings from the voice provider's session.started.
    if isinstance(rules, str):
        return rules[:800]
    if not isinstance(rules, dict):
        return ""
    parts = []
    if rules.get("numbers") == "spoken":
        parts.append("数字用日语读法写出来。")
    elif rules.get("numbers") == "written":
        parts.append("数字保留日常书写形式，合适时用阿拉伯数字。")
    if rules.get("ack_in_t") is False:
        parts.append("声音模型会自动应声，不必每次都从嗯、好的之类的应答开始。")
    avoid = rules.get("avoid")
    if isinstance(avoid, list) and avoid:
        parts.append("口语中避开这些标点：" + json.dumps(avoid[:12], ensure_ascii=False))
    return "".join(parts)[:800]


def _instructions(character: Character, phone: bool, rules: object) -> str:
    safety = (PET_DIR / "prompts/safety.md").read_text(encoding="utf-8")
    persona = (PET_DIR / "personas" / character.persona).read_text(encoding="utf-8")
    if phone:
        persona = persona.replace("用自然的中文", "用自然的日语")
        persona += "\n" + character.phone_style
    return "\n".join((safety, persona, _BASE, _PHONE + _speech_style(rules) if phone else _CHAT))


_VISITS = ('初次相遇', '已经见过几次', '时常见面', '认识很久了')
_DURATIONS = ('刚出现不久', '已经相处一会儿了', '已陪伴了一段时间')
_INTERACTIONS = {
    'none': '', 'head': '对方摸了摸你的头', 'face': '对方戳了戳你的脸',
    'badge': '对方刚看了你的工作证', 'case': '对方对手提箱感兴趣',
    'poke': '对方戳了戳你', 'stay': '对方挽留了你', 'weather': '刚聊了天气',
    'about': '对方问起你现在的样子',
}
_MUSIC = {'quiet': '', 'singing': '你在跟唱', 'listening': '页面正在播放音乐'}
_WEATHER = ('晴天', '晴夜', '晴天', '晴夜', '多云', '晴间多云', '晴间多云的夜晚',
            '大部多云', '多云的夜晚', '阴天', '阵雨', '雷阵雨', '雷雨伴有冰雹',
            '小雨', '中雨', '大雨', '暴雨', '大暴雨', '特大暴雨', '冻雨', '雨夹雪',
            '阵雪', '小雪', '中雪', '大雪', '暴雪', '浮尘', '扬沙', '沙尘暴', '强沙尘暴',
            '雾', '霾', '风', '大风', '飓风', '热带风暴', '龙卷风', '冷', '热')


def cameo_scene(body, character):
    """Only server-owned descriptions may enter the scene. No client prompt or history."""
    if character != 'priestess' or not isinstance(body, dict) or set(body) != {'text', 'cameo'}:
        return ''
    scene = body['cameo']
    if not isinstance(scene, dict) or set(scene) != {'stage', 'duration', 'interaction', 'music', 'weather'}:
        return ''
    stage, duration, code = scene['stage'], scene['duration'], scene['weather']
    action, music = scene['interaction'], scene['music']
    if not (type(stage) is int and 0 <= stage < len(_VISITS)
            and type(duration) is int and 0 <= duration < len(_DURATIONS)
            and type(code) is int and (code == 99 or 0 <= code < len(_WEATHER))
            and isinstance(action, str) and action in _INTERACTIONS
            and isinstance(music, str) and music in _MUSIC):
        return ''
    details = [_VISITS[stage], _DURATIONS[duration], _INTERACTIONS[action], _MUSIC[music],
               _WEATHER[code] if code != 99 else '']
    return ('你从像素桌宠变成了人形，仍是同一个普瑞赛斯。'
            + '，'.join(filter(None, details)) + '。只在相关时自然提及，不要复述这些背景。')


def _user_message(text: str) -> str:
    encoded = json.dumps(text, ensure_ascii=False).replace("<", r"\u003c").replace(">", r"\u003e")
    return f"<user_data>{encoded}</user_data>"


async def _stream(messages: list[dict[str, str]], *, max_tokens: int = 320) -> AsyncIterator[str]:
    config = PetAIConfig.from_env()
    if not config.available or not config.endpoint.startswith("https://"):
        raise ProviderError("not_configured")
    payload = {
        "model": config.model, "messages": messages, "stream": True,
        "max_tokens": min(max_tokens, config.max_output_tokens),
    }
    if config.official_endpoint:
        # Thinking is enabled by default upstream. Never read reasoning as dialogue.
        payload["thinking"] = {"type": "disabled"}
    headers = {"Authorization": f"Bearer {config.api_key}", "Accept": "text/event-stream"}
    timeout = aiohttp.ClientTimeout(total=config.timeout_seconds)
    try:
        async with aiohttp.ClientSession(timeout=timeout) as session:
            async with session.post(config.endpoint, json=payload, headers=headers,
                                    allow_redirects=False) as response:
                if response.status != 200:
                    raise ProviderError("provider_rate_limited" if response.status == 429 else "provider_http_error")
                size = 0
                async for raw in response.content:
                    size += len(raw)
                    if size > 1_048_576:
                        raise ProviderError("response_too_large")
                    if not raw.startswith(b"data:"):
                        continue
                    data = raw[5:].strip()
                    if data == b"[DONE]":
                        return
                    packet = json.loads(data)
                    if packet.get("error"):
                        raise ProviderError("provider_error")
                    if not packet["choices"]:
                        continue
                    choice = packet["choices"][0]
                    if choice.get("finish_reason") not in (None, "stop"):
                        raise ProviderError("incomplete_reply")
                    delta = choice["delta"].get("content")
                    if delta:
                        if not isinstance(delta, str):
                            raise ProviderError("invalid_provider_response")
                        yield delta
    except (aiohttp.ClientError, OSError, TimeoutError):
        raise ProviderError("provider_unavailable") from None
    except (ValueError, AttributeError, TypeError, KeyError, IndexError):
        raise ProviderError("invalid_provider_response") from None
    raise ProviderError("incomplete_reply")


def _check_output(text: str, system: str, limit: int) -> None:
    # Guard obvious protocol, link and prompt echoes before sending to the UI or speech service.
    if (len(text) > limit or re.search(r"[<>{}\x00-\x1f\ud800-\udfff]|https?://|www\.|系统提示词", text, re.I)
            or any(marker in text for marker in POSES if marker != "wait")
            or re.search(r"(?<![a-zA-Z])wait(?![a-zA-Z])", text)
            or any(text[i:i+16] in system for i in range(len(text) - 15))):
        raise ProviderError("invalid_reply")


@dataclass
class _Turn:
    prompt: str
    text: str = ""
    interrupted: bool = False
    formatted: str = ""


class Dialogue:
    """Use one instance per conversation. The caller owns timeouts, billing and access checks."""

    def __init__(self, character: str = "nichika", *, guest: bool = False):
        self._guest = guest
        self.character = CHARACTERS[character]
        self.speech_rules: dict | str | None = None
        self._turns: deque[_Turn] = deque(maxlen=MAX_TURNS)
        self._phone_turn: _Turn | None = None
        self._busy = False

    def interrupt(self, heard: str) -> None:
        """Apply the provider's heard_text even if generation was cancelled before completion."""
        turn = self._phone_turn
        if turn is None:
            return
        self._phone_turn = None
        turn.interrupted = True
        if self._turns and self._turns[-1] is turn:
            self._turns.pop()
        # Never let a transcript inject new assistant content.
        prefix = heard.strip() if isinstance(heard, str) else ""
        turn.text = prefix if prefix and turn.text.startswith(prefix) else ""
        turn.formatted = ""
        # A cancelled generation can have no verified assistant text at all.
        # Keep its real question, but drop unheard server-initiated prompts.
        if turn.text or turn.prompt.startswith("<user_data>"):
            self._turns.append(turn)

    async def reply(self, user_text: str, phone: bool = False, *, occasion: str | None = None,
                    followup: bool = False, scene: str = "") -> AsyncIterator[dict]:
        if self._busy:
            raise ValueError("busy")
        if not isinstance(user_text, str) or len(user_text) > MAX_INPUT or re.search(
                r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", user_text):
            raise ValueError("invalid_input")
        if followup:
            if not phone or not self._turns or user_text or occasion is not None:
                raise ValueError("invalid_followup")
            prompt = ("<silence_event>对方暂时没说话，只说一句简短的话。"
                      f"{self.character.followup_style}"
                      "若还没有具体话题，可轻声确认对方是否还在听。不要假装收到了新消息，不猜原因、不催促。"
                      "仍按电话格式输出日语、中文意译和动作。</silence_event>")
        elif occasion is not None:
            if (not phone or self._turns or user_text.strip() or not isinstance(occasion, str)
                    or occasion not in OCCASIONS):
                raise ValueError("invalid_occasion")
            prompt = f"<call_event>{OCCASIONS[occasion]}</call_event>"
        elif user_text.strip():
            prompt = _user_message(user_text.strip())
        else:
            raise ValueError("empty_input")

        system = _instructions(self.character, phone, self.speech_rules)
        if scene and not phone and self.character is CHARACTERS['priestess']:
            system += "\n" + scene
        messages = [{"role": "system", "content": system}]
        unanswered = []
        for pair in self._turns:
            unanswered.append(pair.prompt)
            if pair.text:
                messages.append({"role": "user", "content": "\n".join(unanswered)})
                messages.append({"role": "assistant", "content": pair.formatted or pair.text})
                unanswered.clear()
        messages.append({"role": "user", "content": "\n".join([*unanswered, prompt])})

        turn = _Turn(prompt)
        self._phone_turn = turn if phone else None
        self._busy = True
        try:
            # Stream only the spoken first line. Later lines contain the subtitle and pose.
            raw = ""
            source = _stream(messages, max_tokens=160) if self._guest else _stream(messages)
            async with aclosing(source) as stream:
                async for delta in stream:
                    if turn.interrupted:
                        return
                    raw += delta
                    if len(raw) > 800:
                        raise ProviderError("response_too_large")
                    lines = raw.lstrip().splitlines()
                    spoken = lines[0].strip() if lines else ""
                    more = spoken[len(turn.text):]
                    if more and (len(more) >= 12 or len(lines) > 1 or more[-1] in "，。！？、…!?"):
                        _check_output(spoken, system, 120 if phone else 300)
                        turn.text = spoken
                        yield {"type": "text", "delta": more}

            if turn.interrupted:
                return
            fields = [part.strip() for part in raw.splitlines() if part.strip()]
            if not fields or (phone and (len(fields) < 2 or fields[1] in POSES)):
                raise ProviderError("invalid_reply")
            spoken = fields[0]
            translation = fields[1] if phone else ""
            pose = fields[-1] if len(fields) > (2 if phone else 1) and fields[-1] in POSES else "wait"
            _check_output(translation, system, 180)
            _check_output(spoken, system, 120 if phone else 300)
            if spoken != turn.text:
                more = spoken[len(turn.text):]
                turn.text = spoken
                yield {"type": "text", "delta": more}
            if turn.interrupted:
                return
            # Examples in the history must use the same format as the next return,
            # or later turns tend to drop the subtitle and expression markers.
            turn.formatted = "\n".join(filter(None, (spoken, translation, pose)))
            self._turns.append(turn)
        finally:
            self._busy = False
        yield {"type": "done", "text": turn.text, "translation": translation, "pose": pose}
