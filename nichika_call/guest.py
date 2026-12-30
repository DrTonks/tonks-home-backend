"""Text-only visitor sessions. Separate ticket, socket and billing pools from administrators."""
import asyncio
from collections import deque
from contextlib import aclosing, suppress
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hmac
import ipaddress
import json
import re
import secrets
import time

from aiohttp import web, WSMsgType

from .engine import CHARACTERS, Dialogue, ProviderError, configured, cameo_scene

DAY_LIMIT = 5
NETWORK_LIMIT = 10
SITE_LIMIT = 50
MAX_INPUT = 200
HANDSHAKE_SECONDS = 6
IDLE_SECONDS = 180
SERVER_TZ = timezone(timedelta(hours=8))
MESSAGES = {
    'daily_limit': '今天的 5 条自由聊天已用完，明天再来吧。',
    'network_limit': '当前网络今天的聊天次数已用完，明天再来吧。',
    'site_limit': '今天全站的访客聊天名额已用完，明天再来吧。',
    'rate_limit': '操作有点频繁，稍后再试吧。',
    'occupied': '当前聊天窗口已打开或名额已满，请稍后重试。',
    'forbidden': '聊天许可失效，请重新打开。',
    'unavailable': '访客聊天暂时不可用。',
}


def today():
    return datetime.now(SERVER_TZ).date().isoformat()


@dataclass(frozen=True)
class Grant:
    expires: float
    day: str
    visitor: bytes
    network: bytes
    character: str


def error(code, status):
    return web.json_response({'code': code, 'message': MESSAGES[code]}, status=status,
                             headers={'Cache-Control': 'no-store'})


class GuestChat:
    def __init__(self, db, origin_allowed, env):
        self.db = db
        self.origin_allowed = origin_allowed
        self.public = env.get('NICHIKA_PUBLIC_ORIGIN') is not None
        # A domain-separated key keeps low-entropy network addresses out of the quota DB.
        secret = env.get('SLEEPY_ADMIN_SECRET', '').encode()
        self.key = hmac.digest(secret, b'tonks/guest-chat/v1', 'sha256')
        self.enabled = bool(secret) and env.get('NICHIKA_GUEST_CHAT', '1') != '0'
        self.tickets = {}
        self.openings = deque()
        self.sends = deque()
        self.active = {}
        self.connections = 0
        with db:
            db.execute('CREATE TABLE IF NOT EXISTS guest_chat '
                       '(day TEXT, scope BLOB, used INTEGER, PRIMARY KEY(day, scope))')
            db.execute('DELETE FROM guest_chat WHERE day < ?', (today(),))

    def digest(self, day, kind, value):
        return hmac.digest(self.key, f'{day}|{kind}|{value}'.encode(), 'sha256')

    def network(self, request, day):
        # Production Apache replaces this header on both routes. Never parse a client XFF chain.
        address = request.headers.get('X-Tonks-Client-IP') if self.public else request.remote
        try:
            ip = ipaddress.ip_address(address)
            if ip.version == 6:
                ip = ip.ipv4_mapped or ipaddress.ip_network((ip, 64), strict=False).network_address
        except ValueError:
            return None
        return self.digest(day, 'network', ip)

    def budget(self, grant, *, charge=False):
        # Take the write lock before checking all three counters. Never await inside this transaction.
        limits = ((grant.visitor, DAY_LIMIT, 'daily_limit'),
                  (grant.network, NETWORK_LIMIT, 'network_limit'), (b'site', SITE_LIMIT, 'site_limit'))
        with self.db as db:
            if charge:
                db.execute('BEGIN IMMEDIATE')
                db.execute('DELETE FROM guest_chat WHERE day < ?', (grant.day,))
            used = dict(db.execute('SELECT scope, used FROM guest_chat WHERE day=? AND scope IN (?,?,?)',
                                   (grant.day, grant.visitor, grant.network, b'site')))
            left, code = min(((cap - used.get(key, 0), reason) for key, cap, reason in limits),
                             key=lambda entry: entry[0])
            if charge and left > 0:
                db.executemany('INSERT INTO guest_chat VALUES (?,?,1) '
                               'ON CONFLICT(day, scope) DO UPDATE SET used=used+1',
                               ((grant.day, key) for key, _, _ in limits))
            return left, code

    def occupied(self, grant):
        return (len(self.active) >= 4 or grant.visitor in self.active
                or list(self.active.values()).count(grant.network) >= 2)

    @staticmethod
    def allowed(events, network, total, per_network):
        now = time.monotonic()
        while events and events[0][0] <= now - 60:
            events.popleft()
        if len(events) >= total or sum(address == network for _, address in events) >= per_network:
            return False
        events.append((now, network))
        return True

    async def access(self, request):
        if not self.origin_allowed(request):
            return error('forbidden', 403)
        character = request.query.get('character')
        visitor = request.headers.get('X-Visitor-Id', '')
        if (request.query.get('mode') != 'chat' or character not in CHARACTERS
                or not re.fullmatch('[0-9a-f]{32}', visitor)):
            return error('forbidden', 403)
        day = today()
        network = self.network(request, day)
        if not network or not self.enabled or not configured():
            return error('unavailable', 503)
        if not self.allowed(self.openings, network, 60, 10):
            return error('rate_limit', 429)
        now = time.monotonic()
        grant = Grant(now + 45, day, self.digest(day, 'visitor', visitor), network, character)
        if self.occupied(grant):
            return error('occupied', 409)
        remaining, code = self.budget(grant)
        if remaining <= 0:
            return error(code, 429)
        # Reopening the dialog supersedes any unused ticket for this visitor.
        self.tickets = {token: old for token, old in self.tickets.items()
                        if old.expires > now and old.visitor != grant.visitor}
        if len(self.tickets) >= 30:
            return error('rate_limit', 429)
        token = secrets.token_urlsafe(32)
        self.tickets[token] = grant
        return web.json_response({'ticket': token, 'character': character, 'remaining': remaining,
                                  'limit': DAY_LIMIT}, headers={'Cache-Control': 'no-store'})

    async def channel(self, request):
        if not self.origin_allowed(request):
            return error('forbidden', 403)
        day = today()
        network = self.network(request, day)
        if not self.enabled or not network:
            return error('unavailable', 503)
        if self.connections >= 8:
            return error('occupied', 429)
        ws = web.WebSocketResponse(max_msg_size=4096, heartbeat=15, compress=False)
        self.connections += 1
        try:
            await ws.prepare(request)
            try:
                async with asyncio.timeout(HANDSHAKE_SECONDS):
                    first = await ws.receive_json()
                token = first.get('ticket') if isinstance(first, dict) else None
                grant = self.tickets.pop(token, None) if isinstance(token, str) else None
                if (not grant or grant.network != network or grant.expires <= time.monotonic()
                        or grant.day != today() or set(first) != {'ticket'}):
                    await ws.send_json({'type': 'end', 'message': MESSAGES['forbidden']})
                elif self.occupied(grant):
                    await ws.send_json({'type': 'end', 'message': MESSAGES['occupied']})
                else:
                    self.active[grant.visitor] = grant.network
                    try:
                        await self.conversation(ws, grant)
                    finally:
                        del self.active[grant.visitor]
            except TimeoutError:
                await ws.send_json({'type': 'end', 'message': '连接超时，请重新打开。'})
            except Exception:
                if not ws.closed:
                    await ws.send_json({'type': 'end', 'message': MESSAGES['unavailable']})
        except (ConnectionError, RuntimeError):
            pass
        finally:
            self.connections -= 1
            # An ordinary HTTP request failed the upgrade. Preserve its 400 response.
            if ws.prepared:
                with suppress(ConnectionError):
                    await ws.close()
        return ws

    async def conversation(self, ws, grant):
        chat = Dialogue(grant.character, guest=True)
        remaining, code = self.budget(grant)
        if remaining > 0:
            ready = {'type': 'ready', 'remaining': remaining}
            if grant.character == 'priestess':
                ready['cameo'] = 1
            await ws.send_json(ready)
        while remaining > 0:
            # aiohttp consumes PING/PONG internally. Only application messages reset this clock.
            async with asyncio.timeout(IDLE_SECONDS):
                packet = await ws.receive()
            if packet.type != WSMsgType.TEXT:
                return
            if grant.day != today():
                await ws.send_json({'type': 'end', 'message': '新的一天到了，请重新打开聊天。'})
                return
            body = json.loads(packet.data)
            text = body.get('text') if isinstance(body, dict) else None
            scene = cameo_scene(body, grant.character)
            if (not isinstance(text, str) or (set(body) != {'text'} and not scene) or not text.strip()
                    or re.search(r'[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]', text)
                    or len(text.encode('utf-16-le')) > 2 * MAX_INPUT):
                await ws.send_json({'type': 'end', 'message': '每次可以发 1 至 200 个字。'})
                return
            if not self.allowed(self.sends, grant.network, 15, 6):
                await ws.send_json({'type': 'end', 'message': MESSAGES['rate_limit']})
                return
            remaining, code = self.budget(grant, charge=True)
            if remaining <= 0:
                break
            remaining -= 1
            try:
                async with aclosing(chat.reply(text, scene=scene)) as stream:
                    async for part in stream:
                        if part['type'] == 'done':
                            part['remaining'] = remaining
                        await ws.send_json(part)
            except (ProviderError, ValueError, TimeoutError):
                await ws.send_json({'type': 'retry', 'remaining': remaining,
                                    'message': '这条没回复成功，已计入今天的额度。'})
        await ws.send_json({'type': 'end', 'remaining': 0, 'code': code, 'message': MESSAGES[code]})
