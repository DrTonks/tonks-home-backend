"""Community avatar lookup. Never request a visitor-provided URL or follow redirects."""
from collections import OrderedDict
import hashlib
import http.client
import json
import re
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from sleepy_app.community.avatars import community_gravatar_url

_LOGIN = re.compile(r'[a-zA-Z0-9](?:[a-zA-Z0-9-]{0,37}[a-zA-Z0-9])?')
_REPO = re.compile(r'[a-zA-Z0-9_.-]{1,100}')
# These GitHub routes look like /owner/repo but do not identify an owner.
_SITE_ROUTES = frozenset({
    'about', 'apps', 'collections', 'contact', 'enterprises', 'events', 'explore', 'features',
    'issues', 'login', 'marketplace', 'notifications', 'orgs', 'organizations', 'pricing', 'pulls',
    'search', 'security', 'settings', 'sponsors', 'topics', 'trending', 'users',
})
_IMAGE_LIMIT = 128 * 1024
_ALLOWED_HOSTS = {'gravatar.com', 'api.github.com', 'avatars.githubusercontent.com'}
_CACHE = OrderedDict()
_LOCK = threading.Lock()
_SLOTS = threading.BoundedSemaphore(4)
_PENDING = {}
_BACKOFF = {}


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


def github_login(website):
    try:
        url = urlsplit(website)
        if url.scheme not in ('https', 'http') or url.netloc.lower() not in ('github.com', 'www.github.com'):
            return None
        # Resolve the account in a profile or repository URL, never a contributor.
        parts = url.path.removeprefix('/').removesuffix('/').split('/')
        login = parts[0].lower()
        if not _LOGIN.fullmatch(login) or '--' in login or login in _SITE_ROUTES:
            return None
        if len(parts) == 1:
            return login
        if len(parts) == 2 and _REPO.fullmatch(parts[1]) and parts[1] not in ('.', '..'):
            return login
    except ValueError:
        pass
    return None


def _get(url, deadline):
    host = urlsplit(url).netloc
    if host not in _ALLOWED_HOSTS or not url.startswith('https://'):
        raise ValueError('Unsupported avatar provider')
    now = time.monotonic()
    if now >= deadline or _BACKOFF.get(host, 0) > now:
        raise TimeoutError()
    request = Request(url, headers={'User-Agent': 'Tonks-Community-Avatar/1.0'})
    try:
        with build_opener(_NoRedirect()).open(request, timeout=min(1.8, deadline - now)) as response:
            data = response.read(_IMAGE_LIMIT + 1)
            if response.status != 200 or not data or len(data) > _IMAGE_LIMIT:
                raise ValueError('Invalid avatar response')
            return data
    except HTTPError as exc:
        exc.close()
        if exc.code == 404:
            return None
        if exc.code in (403, 429):
            _BACKOFF[host] = time.monotonic() + 60
        raise


def _image(url, deadline):
    data = _get(url, deadline)
    if data is None:
        return None
    for signature, mime in [(b'\x89PNG\r\n\x1a\n', 'image/png'), (b'\xff\xd8\xff', 'image/jpeg'),
                            (b'GIF87a', 'image/gif'), (b'GIF89a', 'image/gif')]:
        if data.startswith(signature):
            return mime, data
    if data.startswith(b'RIFF') and data[8:12] == b'WEBP':
        return 'image/webp', data
    raise ValueError('Unsupported avatar format')


def _github(path, deadline):
    data = _get('https://api.github.com/' + path, deadline)
    result = json.loads(data) if data else {}
    if not isinstance(result, dict):
        raise ValueError('Invalid GitHub response')
    return result


def _lookup(login, email):
    deadline = time.monotonic() + 5
    if not login:
        # Only a definite Gravatar 404 authorizes the full-email search.
        photo = _image(community_gravatar_url(email), deadline)
        if photo is not None:
            return photo
        query = urlencode({'q': f'"{email}" in:email type:user', 'per_page': 2})
        result = _github('search/users?' + query, deadline)
        items = result.get('items')
        if (result.get('incomplete_results') or result.get('total_count') != 1
                or not isinstance(items, list) or len(items) != 1 or not isinstance(items[0], dict)):
            return None
        login = items[0].get('login')
        if not isinstance(login, str) or not _LOGIN.fullmatch(login):
            return None
    profile = _github('users/' + login, deadline)
    if str(profile.get('login')).lower() != login.lower():
        return None
    if email and str(profile.get('email')).strip().casefold() != email:
        return None
    ident = profile.get('id')
    if type(ident) is not int or ident < 1:
        return None
    return _image(f'https://avatars.githubusercontent.com/u/{ident}?s=96', deadline)


def remote_photo(email, website):
    """Return a raster image or None. Valid non-GitHub websites never use email lookup."""
    login = github_login(website) if website else None
    if website and not login:
        return None
    key = 'gh:' + login if login else hashlib.sha256(email.encode()).hexdigest()
    with _LOCK:
        cached = _CACHE.get(key)
        if cached and cached[0] > time.monotonic():
            _CACHE.move_to_end(key)
            return cached[1]
        pending = _PENDING.get(key)
        # Followers also occupy HTTP workers, so share the same capacity limit.
        if not _SLOTS.acquire(blocking=False):
            return None
        if not pending:
            _PENDING[key] = threading.Event()
    if pending:
        try:
            if not pending.wait(1.5):
                return None
            with _LOCK:
                return _CACHE.get(key, (0, None))[1]
        finally:
            _SLOTS.release()
    photo = None
    ttl = 60
    try:
        photo = _lookup(login, '' if login else email)
        ttl = 6 * 3600 if photo else 1800
    except (OSError, URLError, http.client.HTTPException, ValueError, RecursionError):
        # Do not log request URLs, especially the email search query.
        pass
    finally:
        with _LOCK:
            _CACHE[key] = (time.monotonic() + ttl, photo)
            _CACHE.move_to_end(key)
            if len(_CACHE) > 256:
                _CACHE.popitem(last=False)
            _PENDING.pop(key).set()
            _SLOTS.release()
    return photo
