# Keep before the catch-all /api/ rule. Only the three WS paths can upgrade.
ProxyPass /api/nichika/guest-chat http://127.0.0.1:9017/api/nichika/guest-chat upgrade=websocket connectiontimeout=3 timeout=70
ProxyPass /api/nichika/chat http://127.0.0.1:9017/api/nichika/chat upgrade=websocket connectiontimeout=3 timeout=70
ProxyPass /api/nichika/phone http://127.0.0.1:9017/api/nichika/phone upgrade=websocket connectiontimeout=3 timeout=70
ProxyPass /api/nichika/ http://127.0.0.1:9017/api/nichika/ connectiontimeout=3 timeout=12
ProxyPassReverse /api/nichika/ http://127.0.0.1:9017/api/nichika/
<Location "/api/nichika/">
    RequestHeader unset Cookie
    # Override client-supplied values on the HTTP grant and the WebSocket upgrade.
    RequestHeader set X-Tonks-Client-IP "expr=%{REMOTE_ADDR}"
    Header always set Cache-Control "no-store"
</Location>
