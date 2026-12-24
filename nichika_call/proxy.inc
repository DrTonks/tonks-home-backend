# Keep before the catch-all /api/ rule. Only the two WS paths can upgrade.
ProxyPass /api/nichika/chat http://127.0.0.1:9017/api/nichika/chat upgrade=websocket connectiontimeout=3 timeout=70
ProxyPass /api/nichika/phone http://127.0.0.1:9017/api/nichika/phone upgrade=websocket connectiontimeout=3 timeout=70
ProxyPass /api/nichika/ http://127.0.0.1:9017/api/nichika/ connectiontimeout=3 timeout=12
ProxyPassReverse /api/nichika/ http://127.0.0.1:9017/api/nichika/
<Location "/api/nichika/">
    RequestHeader unset Cookie
    Header always set Cache-Control "no-store"
</Location>
