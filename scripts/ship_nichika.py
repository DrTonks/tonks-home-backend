"""Deploy only committed dialogue files, separately from PM2 and unrelated work."""
import hashlib
import io
import os
from pathlib import Path
import secrets
import subprocess
import sys
import zipfile

import paramiko

ROOT = Path(__file__).resolve().parents[1]
BASE = '/opt/tonks-dialogue'
PATHS = ['nichika_call', 'pet_ai', 'scripts/ship_nichika.py', 'scripts/ship.mjs']


def git(*args):
    return subprocess.check_output(['git', *args], cwd=ROOT)


class Pin(paramiko.MissingHostKeyPolicy):
    def missing_host_key(self, client, hostname, key):
        expected = os.environ.get('SLEEPY_SSH_SHA256_HEX', '')
        if not secrets.compare_digest(hashlib.sha256(key.asbytes()).hexdigest(), expected):
            raise RuntimeError('Set SLEEPY_SSH_SHA256_HEX to the verified SSH key fingerprint')


def run(client, cmd):
    with client.get_transport().open_session(timeout=15) as channel:
        channel.settimeout(240)
        channel.set_combine_stderr(True)
        channel.exec_command(cmd)
        while chunk := channel.recv(8192):
            print(chunk.decode(errors='replace'), end='')
        if channel.recv_exit_status():
            raise RuntimeError('Remote deployment failed')


def package(rev):
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, 'w', zipfile.ZIP_DEFLATED) as out:
        for f in git('ls-tree', '-r', '--name-only', rev, '--', 'nichika_call', 'pet_ai').decode().splitlines():
            path = Path(f)
            if path.name.startswith('test_') or path.name in ('README.md', 'search_status.py', 'install.py'):
                continue
            if path.suffix in {'.py', '.md', '.json'} or f in {
                    'nichika_call/requirements.txt', 'nichika_call/proxy.inc', 'nichika_call/dialogue.service'}:
                out.writestr(f, git('show', rev + ':' + f))
    return archive.getvalue()


def main():
    subprocess.run([sys.executable, '-m', 'unittest', 'discover', '-s', 'nichika_call', '-t', '.'],
                   check=True, cwd=ROOT)
    if git('status', '--porcelain', '--', *PATHS):
        raise RuntimeError('Commit dialogue changes before deploying')
    rev = git('rev-parse', 'HEAD').decode().strip()
    if git('ls-remote', 'origin', 'refs/heads/main').decode().split()[0] != rev:
        raise RuntimeError('Expected the remote main commit')
    archive = package(rev)
    if sys.argv[1:] == ['--dry-run']:
        print('Release', rev, len(archive), 'bytes')
        return
    if sys.argv[1:]:
        raise SystemExit('pnpm ship --nichika [--dry-run]')
    cfg = Path(os.getenv('SLEEPY_SSH_FILE', ROOT.parent / 'serverSSH.txt'))
    address, password = cfg.read_text(encoding='utf-8-sig').splitlines()[:2]
    user, host = address.strip().split('@', 1)
    with paramiko.SSHClient() as client:
        client.load_system_host_keys()
        client.set_missing_host_key_policy(Pin())
        client.connect(host, username=user, password=password, timeout=15, allow_agent=False, look_for_keys=False)
        stage = BASE + '/upload-' + secrets.token_hex(8)
        run(client, f'install -d -m 755 {BASE} && install -d -m 700 {stage}')
        with client.open_sftp() as sftp:
            try:
                sftp.putfo(io.BytesIO(archive), stage + '/release.zip')
                sftp.putfo(io.BytesIO(git('show', rev + ':nichika_call/install.py')), stage + '/install.py')
                checksum = hashlib.sha256(archive).hexdigest()
                run(client, f'python3 {stage}/install.py {stage}/release.zip {rev} {checksum}')
            finally:
                for name in ['release.zip', 'install.py']:
                    try:
                        sftp.remove(stage + '/' + name)
                    except FileNotFoundError:
                        pass
                sftp.rmdir(stage)


if __name__ == '__main__':
    main()
