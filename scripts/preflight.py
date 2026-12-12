"""Start the REAL compatibility entry with Waitress and isolated temporary data.
No cloud connection, production data or real status upload is performed.
"""
import json, os, socket, subprocess, sys, tempfile, time, urllib.request
from pathlib import Path
ROOT=Path(__file__).resolve().parents[1]

def check_lipsync(code_root, root):
    """Use the staged decoder and a one-second generated WAV, never the live library."""
    import math
    import struct
    import wave
    from importlib.metadata import version
    for line in (code_root / "requirements-lipsync.txt").read_text(encoding="utf-8").splitlines():
        pin = line.partition("#")[0].strip()
        if pin:
            name, expected = pin.split("==")
            if version(name) != expected:
                raise RuntimeError(f"music dependency mismatch: install {pin} before deploying")
    sys.path.insert(0, str(code_root))
    try:
        from sleepy_app.media.lipsync import generate
    finally:
        sys.path.pop(0)
    sample = root / "preflight.wav"
    with wave.open(str(sample), "wb") as stream:
        stream.setparams((1, 2, 12000, 0, "NONE", "not compressed"))
        tone = struct.pack("<20h", *(int(14000 * math.sin(math.pi * i / 10)) for i in range(20)))
        stream.writeframes(bytes(6000) + tone * 300 + bytes(6000))
    frames = generate(sample)
    if len(frames) != 24 or max(frames[8:16]) < 128 or any(frames[:3] + frames[-3:]):
        raise RuntimeError("music lip-sync preflight failed: invalid amplitude or timing")
    print("PASS: offline music lip-sync, temporary WAV and 24 frames")


def main(code_root=ROOT, require_lipsync=False):
    with tempfile.TemporaryDirectory(prefix='sleepy-preflight-') as directory:
        root=Path(directory)
        if require_lipsync:
            check_lipsync(code_root, root)
        (root/'data.json').write_text(json.dumps({'host':'127.0.0.1','status_list':[],'status':0}))
        with socket.socket() as sock:
            sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
        env={k:v for k,v in os.environ.items() if not k.startswith('SLEEPY_')}
        env.update(SLEEPY_DATA_DIR=directory,SLEEPY_ENV_FILE=str(root/'absent.env'),SLEEPY_HOST='127.0.0.1',SLEEPY_PORT=str(port),PYTHONIOENCODING='utf-8')
        env.update(SLEEPY_DATA_FILE=str(root/'data.json'),SLEEPY_MUSIC_DIR=str(root/'music'),SLEEPY_GITHUB_CACHE_FILE=str(root/'github.json'),SLEEPY_ARTICLE_MANIFEST=str(root/'article-comments-manifest.json'))
        for key in ['ANALYTICS','AGENT_ACTIVITY','RECOMMENDATIONS','COMMUNITY']:env['SLEEPY_'+key+'_DB']=str(root/(key+'.sqlite3'))
        with (root/'server.log').open('w',encoding='utf-8') as log:
            process=subprocess.Popen([sys.executable,str(code_root/'server.py')],cwd=root,env=env,stdout=log,stderr=log,creationflags=getattr(subprocess,'CREATE_NO_WINDOW',0))
            try:
                for _ in range(100):
                    if process.poll() is not None:raise RuntimeError('Startup failed; '+(root/'server.log').read_text(encoding='utf-8'))
                    try:
                        with urllib.request.urlopen(f'http://127.0.0.1:{port}/get/status_list',timeout=.5) as response:
                            if response.status==200:break
                    except OSError:time.sleep(.1)
                else:raise RuntimeError('Startup timeout')
                for route in ['/online_count','/blog/views?slugs=preflight','/blog/community/comments/about','/music/list','/diary']:
                    with urllib.request.urlopen(f'http://127.0.0.1:{port}'+route,timeout=5) as response:
                        assert response.status==200,route
                print('PASS: real Waitress entry, non-project cwd, isolated data, six HTTP routes')
            finally:
                process.terminate()
                try:process.wait(timeout=10)
                except subprocess.TimeoutExpired:process.kill();process.wait(timeout=5)
if __name__=='__main__':
    import argparse
    parser = argparse.ArgumentParser()
    parser.add_argument('--code-root', type=Path, default=ROOT)
    parser.add_argument('--require-lipsync', action='store_true')
    args = parser.parse_args()
    main(args.code_root.resolve(), args.require_lipsync)
