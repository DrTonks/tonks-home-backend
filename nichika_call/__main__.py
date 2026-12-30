"""Dialogue service, separate from the production WSGI/Waitress process."""
import asyncio
from collections import deque
from contextlib import aclosing, suppress
from datetime import date
from hmac import compare_digest
import json
import os
from pathlib import Path
import secrets
import sqlite3
import time
from urllib.parse import urlsplit

from aiohttp import web, WSMsgType
from dotenv import load_dotenv

from . import duplex
from .guest import GuestChat
from .balances import get_balances
from .engine import CHARACTERS, Dialogue, OCCASIONS, configured, ProviderError, cameo_scene

MAX_CALL = duplex.MAX_CALL
DAILY_SECONDS = 1200
ROOT = Path(__file__).resolve().parents[1]


def read_key():
    filename = os.environ.get('NICHIKA_FISH_KEY_FILE')
    if filename:
        return from_file(filename)
    token = os.environ.get('FISH_AUDIO_API_KEY', '').strip()
    return token if token and not any(c.isspace() for c in token) else ''


def billing_key():
    filename = os.environ.get('NICHIKA_BILLING_KEY_FILE')
    return from_file(filename) if filename else read_key()


def from_file(filename):
    try:
        token = Path(filename).read_text(encoding='utf-8-sig').strip()
    except (OSError, UnicodeError):
        return ''
    return token if token and not any(c.isspace() for c in token) else ''


class Quota:
    """Reserve before connecting. Crashes retain the reservation. Never record speech or identity."""
    def __init__(self, filename):
        self.db = sqlite3.connect(filename, timeout=1)
        with self.db:
            self.db.execute('CREATE TABLE IF NOT EXISTS usage (day TEXT PRIMARY KEY, seconds INTEGER, messages INTEGER)')

    def reserve(self, seconds=0, messages=0):
        today = date.today().isoformat()
        with self.db:
            self.db.execute('DELETE FROM usage WHERE day < ?', (today,))
            self.db.execute('INSERT OR IGNORE INTO usage VALUES (?,0,0)', (today,))
            updated = self.db.execute(
                'UPDATE usage SET seconds=seconds+?,messages=messages+? WHERE day=? AND seconds+?<=? AND messages+?<=150',
                (seconds, messages, today, seconds, DAILY_SECONDS, messages))
            return today if updated.rowcount else None

    def can_call(self):
        used = self.db.execute('SELECT seconds FROM usage WHERE day=?', (date.today().isoformat(),)).fetchone()
        return used is None or used[0] + MAX_CALL <= DAILY_SECONDS

    def settle(self, day, seconds):
        with self.db:
            self.db.execute('UPDATE usage SET seconds=MAX(0,seconds-?) WHERE day=?',
                            (max(0, MAX_CALL - seconds), day))


def local_origin(request):
    origin = request.headers.get('Origin', '')
    if request.remote not in ('127.0.0.1', '::1'):
        return False
    public_origin = os.environ.get('NICHIKA_PUBLIC_ORIGIN')
    if public_origin is not None:
        return public_origin.startswith('https://') and origin == public_origin
    try:
        parsed = urlsplit(origin)
        return (parsed.scheme in ('http', 'https') and parsed.hostname in ('localhost', '127.0.0.1', '::1')
                and parsed.netloc == request.host and not parsed.username
                and not parsed.path and not parsed.query and not parsed.fragment)
    except ValueError:
        return False


def create_app(filename=None):
    filename = filename or os.getenv("NICHIKA_USAGE_DB")
    app = web.Application(client_max_size=2048)
    path = Path.home() / '.tonks' / 'phone-usage.sqlite3' if filename is None else None
    if path:
        path.parent.mkdir(parents=True, exist_ok=True)
    quota = Quota(filename or path)
    tickets = {}
    chat_times = deque()
    connections = set()
    call_lock = asyncio.Lock()
    probe_lock = asyncio.Lock()
    reachable = False
    probe_after = 0

    async def voice_available():
        # Only for the production gateway. Never open a paid session to ring.
        nonlocal reachable, probe_after
        async with probe_lock:
            if time.monotonic() >= probe_after:
                reachable = await duplex.reachable()
                probe_after = time.monotonic() + (60 if reachable else 15)
            return reachable

    def require_admin(request):
        if not local_origin(request):
            raise web.HTTPForbidden()
        expected = os.environ.get('SLEEPY_ADMIN_SECRET', '').encode()
        if not expected or not compare_digest(expected, request.headers.get('X-Admin-Secret', '').encode()):
            raise web.HTTPForbidden()

    async def balances(request):
        require_admin(request)
        return web.json_response(await get_balances(billing_key()), headers={'Cache-Control': 'no-store'})

    async def health(request):
        return web.Response(text='ok')

    async def access(request):
        require_admin(request)
        mode = request.query.get('mode', 'phone')
        character = request.query.get('character', 'nichika')
        if mode not in ('phone', 'chat') or character not in CHARACTERS:
            raise web.HTTPBadRequest()
        if not configured() or (mode == 'phone' and not read_key()):
            raise web.HTTPServiceUnavailable()
        if mode == 'phone':
            if call_lock.locked():
                raise web.HTTPConflict()
            if not quota.can_call():
                raise web.HTTPTooManyRequests()
            if os.environ.get('NICHIKA_PUBLIC_ORIGIN') and not await voice_available():
                raise web.HTTPBadGateway()
        now = time.monotonic()
        for key, (expiry, _, _) in list(tickets.items()):
            if expiry <= now:
                del tickets[key]
        if len(tickets) >= 10:
            raise web.HTTPTooManyRequests()
        token = secrets.token_urlsafe(32)
        tickets[token] = (now + 45, mode, character)
        return web.json_response({'ticket': token, 'seconds': MAX_CALL, 'character': character},
                                 headers={'Cache-Control': 'no-store'})

    async def authenticate(ws, mode):
        async with asyncio.timeout(6):
            first = await ws.receive_json()
        if not isinstance(first, dict):
            raise duplex.EndCall('管理员许可失效，请重新打开')
        token, occasion = first.get('ticket'), first.get('occasion', 'outgoing')
        ticket = tickets.pop(token, None) if isinstance(token, str) else None
        if not ticket:
            raise duplex.EndCall('管理员许可失效，请重新打开')
        expiry, purpose, character = ticket
        if (purpose != mode or expiry <= time.monotonic() or first.keys() - {'ticket', 'occasion'}
                or not isinstance(occasion, str) or occasion not in OCCASIONS):
            raise duplex.EndCall('管理员许可失效，请重新打开')
        return occasion, character

    async def phone(ws, occasion, character):
        if call_lock.locked():
            raise duplex.EndCall('电话占线，请稍后再试')
        async with call_lock:
            day = quota.reserve(seconds=MAX_CALL)
            if not day:
                raise duplex.EndCall('今日通话额度不足')
            start = time.monotonic()
            try:
                async with asyncio.timeout(MAX_CALL):
                    await duplex.converse(ws, read_key(), occasion, character,
                                          call_deadline=start + MAX_CALL)
            except TimeoutError:
                raise duplex.EndCall('通话已到时或连接超时')
            finally:
                quota.settle(day, int(time.monotonic() - start) + 1)

    async def chat(ws, character):
        if not configured():
            raise duplex.EndCall('还没有配置对话服务')
        dialogue = Dialogue(character)
        await ws.send_json({'type': 'ready', 'cameo': 1} if character == 'priestess' else {'type': 'ready'})
        while True:
            async with asyncio.timeout(900):
                packet = await ws.receive()
            if packet.type != WSMsgType.TEXT:
                return
            body = json.loads(packet.data)
            text = body.get('text') if isinstance(body, dict) else None
            if not isinstance(text, str) or not 1 <= len(text.strip()) <= 500:
                raise duplex.EndCall('每次可以发 1 至 500 个字')
            now = time.monotonic()
            while chat_times and now - chat_times[0] >= 60:
                chat_times.popleft()
            if len(chat_times) >= 15 or not quota.reserve(messages=1):
                await ws.send_json({'type': 'retry', 'message': '已达到聊天额度，晚些再试吧'})
                continue
            chat_times.append(now)
            try:
                async with aclosing(dialogue.reply(text, scene=cameo_scene(body, character))) as stream:
                    async for part in stream:
                        await ws.send_json(part)
            except (ProviderError, ValueError, TimeoutError):
                await ws.send_json({'type': 'retry', 'message': '这条没回复成功，可以重试'})

    async def channel(request):
        if not local_origin(request):
            raise web.HTTPForbidden()
        if len(connections) >= 8:
            raise web.HTTPTooManyRequests()
        ws = web.WebSocketResponse(max_msg_size=4096, heartbeat=15, compress=False)
        connections.add(ws)
        try:
            await ws.prepare(request)
            try:
                mode = request.match_info['mode']
                occasion, character = await authenticate(ws, mode)
                if mode == 'phone':
                    await phone(ws, occasion, character)
                else:
                    await chat(ws, character)
            except duplex.EndCall as exc:
                await ws.send_json({'type': 'end', 'message': str(exc)})
            except TimeoutError:
                await ws.send_json({'type': 'end', 'message': '连接超时，请重新打开'})
            except Exception:
                if not ws.closed:
                    await ws.send_json({'type': 'end', 'message': '连接中断，请检查服务或语音额度'})
        except (ConnectionError, RuntimeError):
            pass
        finally:
            connections.discard(ws)
            # An ordinary HTTP request failed the upgrade. Preserve its 400 response.
            if ws.prepared:
                with suppress(ConnectionError):
                    await ws.close()
        return ws

    async def cleanup(_):
        quota.db.close()

    guest = GuestChat(quota.db, local_origin, os.environ)
    app.router.add_post('/api/nichika/guest-access', guest.access)
    app.router.add_get('/api/nichika/guest-chat', guest.channel)
    app.router.add_get('/health', health)
    app.router.add_post('/api/nichika/balances', balances)
    app.router.add_post('/api/nichika/access', access)
    app.router.add_get('/api/nichika/{mode:chat|phone}', channel)
    app.on_cleanup.append(cleanup)
    return app


if __name__ == '__main__':
    if env_file := os.getenv('NICHIKA_CONFIG_FILE'):
        # The parent API uses other credentials. Import only what this worker needs.
        for name, value in json.loads(Path(env_file).read_text(encoding='utf-8')).items():
            if value and (name == 'SLEEPY_ADMIN_SECRET' or name.startswith('SLEEPY_AI_')):
                os.environ.setdefault(name, value)
    else:
        load_dotenv(ROOT / '.env', override=False)
    if os.getenv('NICHIKA_PUBLIC_ORIGIN') and not (
            configured() and read_key() and billing_key() and os.getenv('SLEEPY_ADMIN_SECRET')):
        raise RuntimeError('Missing required dialogue credentials')
    web.run_app(create_app(), host='127.0.0.1', port=9017, access_log=None, handler_cancellation=True)
