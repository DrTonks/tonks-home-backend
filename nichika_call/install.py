"""First install + atomic update for the isolated admin dialogue service (Ubuntu)."""
import fcntl
import hashlib
import os
from pathlib import Path
import re
import subprocess
import sys
import time
from urllib.request import build_opener, ProxyHandler
import zipfile

BASE = Path('/opt/tonks-dialogue')
CURRENT = BASE / 'current'
UNIT = Path('/etc/systemd/system/tonks-dialogue.service')
SITE = Path('/etc/apache2/sites-enabled/default-ssl.conf')
INC = Path('/etc/apache2/conf-available/tonks-nichika.inc')
SECRET = BASE / 'private'
SERVICE = UNIT.name
RUN = subprocess.run


def run(*args):
    RUN(args, check=True)


def replace(path, data, mode=0o644):
    if data is None:
        path.unlink(missing_ok=True)
        return
    tmp = path.with_suffix(path.suffix + '.tonks-new')
    tmp.write_bytes(data)
    tmp.chmod(mode)
    os.replace(tmp, path)


def point_to(path):
    tmp = BASE / 'next'
    tmp.unlink(missing_ok=True)
    tmp.symlink_to(path)
    os.replace(tmp, CURRENT)


def health():
    http = build_opener(ProxyHandler({}))
    for _ in range(25):
        try:
            with http.open('http://127.0.0.1:9017/health', timeout=1) as r:
                if r.read(16) == b'ok':
                    return
        except OSError:
            pass
        time.sleep(.4)
    raise RuntimeError('Dialogue health check failed')


def gateway():
    # Check this server's TLS virtual host, not DNS or an intermediate cache.
    result = subprocess.check_output([
        'curl', '-sS', '--max-time', '8', '--resolve', 'tonks.top:443:127.0.0.1',
        '--noproxy', '*', '-X', 'POST', '-H', 'Origin: https://tonks.top',
        '-o', '/dev/null', '-w', '%{http_code}', 'https://tonks.top/api/nichika/access?mode=chat'])
    if result != b'403':
        raise RuntimeError('Unexpected anonymous gateway response')


def update(release, config):
    credentials = SECRET / 'api.json'
    targets = [UNIT, INC, SITE, credentials]
    if SITE.is_symlink() or not SITE.is_file():
        raise RuntimeError('Check tonks.top TLS virtual host layout')
    old = {p: p.read_bytes() if p.exists() else None for p in targets}
    old_link = CURRENT.resolve() if CURRENT.is_symlink() else None
    conf = SITE.read_text()
    main = next((s for s in re.findall(r'<VirtualHost [^>]+>.*?</VirtualHost>', conf, re.S)
                 if re.search(r'(?m)^\s*ServerName\s+tonks\.top\s*$', s)), None)
    include = 'Include ' + str(INC)
    anchor = 'ProxyPass /api/ http://127.0.0.1:9010/'
    if main is None or main.count(anchor) != 1:
        raise RuntimeError('Expected the existing API proxy for tonks.top')
    if include not in main:
        conf = conf.replace(main, main.replace(anchor, include + '\n    ' + anchor), 1)
    try:
        replace(credentials, config, 0o600)
        point_to(release)
        replace(UNIT, (release / 'nichika_call/dialogue.service').read_bytes())
        replace(INC, (release / 'nichika_call/proxy.inc').read_bytes())
        if conf.encode() != old[SITE]:
            replace(SITE, conf.encode(), SITE.stat().st_mode & 0o777)
        run('apachectl', 'configtest')
        run('systemctl', 'daemon-reload')
        run('systemctl', 'restart', SERVICE)
        health()
        run('systemctl', 'reload', 'apache2')
        gateway()
        run('systemctl', 'enable', SERVICE)
    except BaseException:
        if old_link:
            point_to(old_link)
        else:
            RUN(['systemctl', 'disable', '--now', SERVICE])
            CURRENT.unlink(missing_ok=True)
        for p, data in old.items():
            replace(p, data, p.stat().st_mode & 0o777 if p.exists() else 0o644)
        run('systemctl', 'daemon-reload')
        if old_link:
            run('systemctl', 'restart', SERVICE)
        run('apachectl', 'configtest')
        run('systemctl', 'reload', 'apache2')
        raise


def main(archive, revision, checksum):
    if sys.version_info < (3, 11):
        raise RuntimeError('Python 3.11 or newer is required')
    if not re.fullmatch(r'[0-9a-f]{40}', revision):
        raise ValueError('Invalid commit')
    if hashlib.sha256(Path(archive).read_bytes()).hexdigest() != checksum:
        raise ValueError('Invalid archive')
    if not all((SECRET / item).is_file() for item in ('fish', 'billing')):
        raise RuntimeError('Configure the protected Fish credential first')
    release = BASE / 'releases' / revision
    release.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(archive) as z:
        z.extractall(release)
    req = release / 'nichika_call/requirements.txt'
    env = BASE / 'envs' / hashlib.sha256(req.read_bytes()).hexdigest()[:16]
    if not (env / 'ready').is_file():
        run('python3', '-m', 'venv', str(env))
        run(str(env / 'bin/python'), '-m', 'pip', 'install', '--quiet', '--disable-pip-version-check', '-r', str(req))
        (env / 'ready').touch()
    if not (release / 'venv').exists():
        (release / 'venv').symlink_to(env)
    RUN([str(env / 'bin/python'), '-B', '-c', 'import nichika_call.__main__'], cwd=release, check=True)
    # A dedicated credential contains only this worker's required inputs.
    # Do not print config or pass secrets on the command line.
    config = subprocess.check_output([str(env / 'bin/python'), '-B', '-c', """
import json
from dotenv import dotenv_values
keys = {'SLEEPY_ADMIN_SECRET', 'SLEEPY_AI_API_KEY', 'SLEEPY_AI_ENDPOINT', 'SLEEPY_AI_MODEL',
        'SLEEPY_AI_SEARCH_API_KEY', 'SLEEPY_AI_TIMEOUT', 'SLEEPY_AI_MAX_TOKENS'}
values = dotenv_values('/var/sleepy/.env')
print(json.dumps({k: v for k, v in values.items() if k in keys and v}))
"""])
    update(release, config)
    print('Admin dialogue service ready', revision[:12])


if __name__ == '__main__':
    with (BASE / '.lock').open('a') as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        main(*sys.argv[1:])
