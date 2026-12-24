"""Short-lived, server-only balance snapshots for the authenticated admin view."""
import asyncio
from copy import deepcopy
from datetime import datetime, timezone
from decimal import Decimal
import hashlib
import json
import re
import time
import urllib.request

import aiohttp

from pet_ai.config import PetAIConfig


DEEPSEEK_URL = 'https://api.deepseek.com/user/balance'
FISH_URL = 'https://api.fish.audio/wallet/self/api-credit'
TTL = 60
_LIMIT = 16 * 1024
_lock = asyncio.Lock()
_cached = None


def _amount(value) -> str:
    # No floating-point arithmetic. Do not forward arbitrary provider fields,
    # identifiers or error bodies to the browser.
    text = str(value)
    if not re.fullmatch(r'-?[0-9]{1,18}(?:\.[0-9]{1,24})?(?:[Ee][+-]?[0-9]{1,2})?', text):
        raise ValueError('invalid amount')
    return format(Decimal(text), 'f')


def _parse(provider, data):
    if not isinstance(data, dict):
        raise ValueError('invalid wallet')
    if provider == 'fish':
        # API credit is USD. A subscription quota or API-key spend limit is a
        # different figure and must not be added to the account balance.
        return {'balances': [{'currency': 'USD', 'total': _amount(data['credit'])}]}
    items = data['balance_infos']
    if not isinstance(items, list) or not items or len(items) > 2:
        raise ValueError('invalid balances')
    result = {'balances': []}
    for item in items:
        if not isinstance(item, dict) or item.get('currency') not in ('CNY', 'USD'):
            raise ValueError('invalid currency')
        row = {'currency': item['currency'], 'total': _amount(item['total_balance'])}
        for key in ('granted', 'topped_up'):
            raw = item.get(key + '_balance')
            if raw is not None:
                row[key] = _amount(raw)
        result['balances'].append(row)
    if isinstance(data.get('is_available'), bool):
        result['available'] = data['is_available']
    return result


async def _fetch(session, provider, name, key):
    row = {'id': provider, 'name': name, 'status': 'not_configured', 'balances': []}
    if not key:
        return row
    row['status'] = 'unavailable'
    try:
        url = FISH_URL if provider == 'fish' else DEEPSEEK_URL
        proxy = urllib.request.getproxies().get('https') if provider == 'fish' else None
        headers = {'Authorization': 'Bearer ' + key, 'Accept': 'application/json'}
        async with session.get(url, headers=headers, allow_redirects=False, proxy=proxy) as response:
            if response.status != 200:
                row['status'] = {401: 'unauthorized', 403: 'unauthorized',
                                 429: 'rate_limited'}.get(response.status, 'unavailable')
                return row
            body = bytearray()
            async for chunk in response.content.iter_chunked(4096):
                body.extend(chunk)
                if len(body) > _LIMIT:
                    return row
            row.update(_parse(provider, json.loads(body, parse_float=str)))
            row['status'] = 'ok'
    except (aiohttp.ClientError, OSError, ValueError, KeyError, RecursionError):
        # Each provider fails independently. Cancellation must still propagate.
        pass
    return row


async def get_balances(fish_key: str) -> dict:
    """Coalesce concurrent requests. Cache safe display data only, never the keys."""
    global _cached
    config = PetAIConfig.from_env()
    # Send credentials only to fixed official URLs. A proxy's primary key is
    # never the credential for a DeepSeek wallet, even if copied into search.
    main_key = config.api_key if config.official_endpoint else ''
    providers = [('deepseek', 'DeepSeek', main_key), ('fish', 'Fish Audio', fish_key)]
    if config.search_api_key and config.search_api_key != config.api_key:
        providers.append(('deepseek_search', 'DeepSeek 搜索', config.search_api_key))
    fingerprint = tuple(hashlib.sha256(key.encode()).digest() for _, _, key in providers)
    async with _lock:
        if _cached and _cached[0] == fingerprint and _cached[1] > time.monotonic():
            return deepcopy(_cached[2])
        timeout = aiohttp.ClientTimeout(total=4, connect=2.5)
        async with aiohttp.ClientSession(timeout=timeout, cookie_jar=aiohttp.DummyCookieJar()) as session:
            rows = await asyncio.gather(*(_fetch(session, *args) for args in providers))
        snapshot = {'providers': rows, 'checked_at': datetime.now(timezone.utc).isoformat()}
        _cached = (fingerprint, time.monotonic() + TTL, snapshot)
        return deepcopy(snapshot)
