"""Shared HTTP presentation for preview and all published community avatars."""
import base64
from urllib.parse import quote

from flask import Response, redirect

from sleepy_app.community.avatars import community_avatar_svg, community_qq_avatar_url, community_qq_number
from sleepy_app.community.remote_avatars import remote_photo
from sleepy_app.community.store import EMAIL_RE


def _resolve(email, website, local):
    email = str(email or '').strip().casefold()
    if not local and len(email) <= 254 and EMAIL_RE.fullmatch(email):
        qq = community_qq_number(email)
        if qq:
            return 'redirect', community_qq_avatar_url(qq)
        # Aliases do not reveal the QQ number. Do not submit them to email lookup.
        if website is not None and email.rsplit('@', 1)[1] not in ('qq.com', 'vip.qq.com', 'foxmail.com'):
            photo = remote_photo(email, str(website or '').strip())
            if photo:
                return photo
    return 'image/svg+xml', community_avatar_svg(email)


def preview_url(email, website, local=False):
    mime, body = _resolve(email, website, local)
    if mime == 'redirect':
        return body
    if mime == 'image/svg+xml':
        return 'data:image/svg+xml,' + quote(body, safe='')
    return f'data:{mime};base64,' + base64.b64encode(body).decode('ascii')


def avatar_response(avatar, fallback=False):
    mime, body = _resolve(avatar['email'], avatar.get('website') or '', fallback)
    if mime == 'redirect':
        response = redirect(body)
    else:
        response = Response(body, mimetype=mime)
        response.headers['Content-Security-Policy'] = "default-src 'none'"
    response.headers['X-Content-Type-Options'] = 'nosniff'
    response.headers['Referrer-Policy'] = 'no-referrer'
    ttl = 60 if mime == 'image/svg+xml' and not fallback else 3600
    response.headers['Cache-Control'] = f'public, max-age={ttl}'
    return response
