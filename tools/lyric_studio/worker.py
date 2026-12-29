"""One local lyric worker. Only the queue API receives administrator credentials."""

import argparse
from base64 import b64encode
from contextlib import contextmanager
from getpass import getpass
from hashlib import sha256
import http.client as http
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
import time
from urllib.parse import urlsplit

HERE = Path(__file__).resolve().parent
SECRET = "SLEEPY_ADMIN_SECRET"
MAX_FRAMES = 30 * 60 * 24
MAX_LYRICS = 2 << 20
MAX_AUDIO = 256 << 20
API_PATH = "/music/calibration"


class WorkerError(Exception):
    """Fixed local messages only. Never log response bodies or request headers."""


class AuthError(WorkerError):
    """A persistent credential error must stop polling."""


class Client:
    def __init__(self, base, secret):
        url = urlsplit(base)
        local = url.scheme == "http" and url.hostname in ("127.0.0.1", "::1", "localhost")
        if (not url.hostname or url.username is not None or url.query or url.fragment
                or url.path.rstrip("/") not in ("", "/api") or (not local and url.scheme != "https")):
            raise WorkerError("请指定 HTTPS 站点的 API 根路径，明文仅限本机")
        self.connection = http.HTTPConnection if local else http.HTTPSConnection
        self.host, self.port = url.hostname, url.port
        self.prefix = url.path.rstrip("/")
        self.secret = secret

    @contextmanager
    def request(self, path, payload=None):
        # Construct all endpoints locally. http.client never follows redirects.
        conn = self.connection(self.host, self.port, timeout=45)
        try:
            headers = {"Cache-Control": "no-cache"}
            if payload is None:
                conn.request("GET", self.prefix + path, headers=headers)
            else:
                headers.update({"X-Admin-Secret": self.secret, "Content-Type": "application/json"})
                body = json.dumps(payload, ensure_ascii=False).encode()
                conn.request("POST", self.prefix + API_PATH, body, headers)
            response = conn.getresponse()
            if response.status in (401, 403):
                raise AuthError("管理员身份校验失败")
            if response.status != 200:
                raise WorkerError("服务未正常响应，请检查站点地址和网络")
            yield response
        finally:
            conn.close()

    def action(self, action, **data):
        with self.request(API_PATH, dict(action=action, **data)) as response:
            result = json.loads(response.read(65537))
        if isinstance(result, dict) and result.get("code") == "not authorized":
            raise AuthError("管理员身份校验失败")
        if not isinstance(result, dict) or result.get("success") is not True:
            raise WorkerError(f"操作 {action} 被拒绝，请检查管理员登录和任务版本")
        return result

    def download(self, route, dest, limit, expected):
        digest = sha256()
        with self.request(route) as response, dest.open("xb") as out:
            while block := response.read(256 << 10):
                if out.tell() + len(block) > limit:
                    raise WorkerError("文件过大")
                digest.update(block)
                out.write(block)
            if not out.tell() or digest.hexdigest() != expected:
                raise WorkerError("资源为空或指纹不符，已停止处理")


def validate(job):
    if not isinstance(job, dict) or job.get("status") != "working":
        raise WorkerError("任务状态异常")
    fields = {"filename": r"[A-Za-z0-9_-][A-Za-z0-9_.-]{0,245}\.(?i:mp3|wav|flac|ogg|m4a|aac)",
              "version": r"[0-9a-f]{32}", "lease": r"[0-9a-f]{32}",
              "audioSha256": r"[0-9a-f]{64}", "lyricsSha256": r"[0-9a-f]{64}"}
    for field, pattern in fields.items():
        if not isinstance(job.get(field), str) or not re.fullmatch(pattern, job[field]):
            raise WorkerError("任务描述不完整")
    if (type(job.get("leaseUntil")) is not int or job["leaseUntil"] <= time.time()
            or type(job.get("frameCount")) is not int or not 0 < job["frameCount"] <= MAX_FRAMES):
        raise WorkerError("任务已过期或长度异常")


def decode(source, seconds, ffmpeg):
    # libsndfile does not normally decode M4A/AAC. Match server decoder limits.
    if source.suffix not in (".m4a", ".aac"):
        return source
    if not ffmpeg:
        import imageio_ffmpeg

        ffmpeg = imageio_ffmpeg.get_ffmpeg_exe()
    dest = source.parent / "decoded.wav"
    subprocess.run(
        [str(ffmpeg), "-nostdin", "-v", "error", "-max_alloc", str(32 << 20),
         "-protocol_whitelist", "file", "-format_whitelist", "mov,aac",
         "-i", str(source), "-map", "0:a:0", "-t", str(seconds + 1),
         "-ac", "2", "-ar", "44100", str(dest)],
        check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=120,
    )
    return dest


def include_vocalises(analysis, approved):
    """Select reviewed lead intervals for both the listening desk and the upload."""
    from sleepy_app.media.calibration import FORMS, FPS

    perf = analysis.get("performance") or {"rows": [], "breaths": []}
    rows = analysis["rows"]
    selected = []
    for a, b, shape in approved:
        if (type(a) is not int or type(b) is not int or not 0 <= a < b <= analysis["duration"]
                or shape not in FORMS or shape == "closed"):
            raise WorkerError("无词演唱标注无效")
        gap = next((i for i, (left, right) in enumerate(zip(rows, rows[1:]))
                    if left["end"] <= a and b <= right["start"]), None)
        if gap is None or any(x < b and y > a for x, y in perf["breaths"]):
            continue
        start, stop = (a * FPS + 999) // 1000, (b * FPS + 999) // 1000
        data = analysis["mouth"][start:stop]
        if len(data) == stop - start and any(data):
            selected.append([a, b, shape])
            # Replace a detected candidate with its reviewed boundaries.
            extra = analysis["extra"]
            extra[:] = [r for r in extra if r["end"] <= a or r["start"] >= b]
            extra.append(dict(after=gap, start=a, end=b, enabled=True))
    if not selected:
        return False
    analysis["extra"].sort(key=lambda r: r["start"])
    analysis["performance"] = dict(perf, vocalises=selected)
    return True


def process(client, job, opts, folder):
    import soundfile as sf
    import clocks
    from sleepy_app.media.calibration import eligible, validate_result

    name, count = job["filename"], job["frameCount"]
    resource = name + "?source=" + job["version"]
    lyrics = folder / "source.lrc"
    client.download("/music/lyrics/" + resource, lyrics, MAX_LYRICS, job["lyricsSha256"])
    # Reject multi-performer headers, offsets and bad clocks before fetching audio.
    if not eligible(job, lyrics.read_bytes()):
        raise WorkerError("仅处理带时间戳的单人歌词")
    rows = clocks.read(lyrics, round(count * 1000 / 24))
    if len(rows) > 3000:
        raise WorkerError("分句过多，请拆分声部")
    source = folder / ("source" + Path(name).suffix.lower())
    client.download("/music/" + resource, source, MAX_AUDIO, job["audioSha256"])
    mix = decode(source, count / 24, opts.ffmpeg)
    info = sf.info(mix)
    if (info.channels not in (1, 2) or not 8000 <= info.samplerate <= 192000
            or not 0 < info.duration <= count / 24 + 1):
        raise WorkerError("音频格式或时长异常")
    out = folder / "studio"
    args = [sys.executable, "-B", str(HERE / "calibrate.py"), "--mix", str(mix),
            "--lyrics", str(lyrics), "--isolate", str(opts.isolate), "--out", str(out)]
    if getattr(opts, "phones", None):
        args += ["--phones", str(opts.phones)]
    if opts.model:
        args += ["--model", str(opts.model), "--language", opts.language]

    # A separate process frees all model/GPU memory between jobs. The model never
    # receives the worker's credentials or the server's requested filenames.
    env = dict(os.environ, HF_HUB_OFFLINE="1", TRANSFORMERS_OFFLINE="1", PYTHONUTF8="1")
    env.pop(SECRET, None)
    remaining = job["leaseUntil"] - time.time() - 60
    if remaining <= 0:
        raise WorkerError("剩余租期不足")
    subprocess.run(args, env=env, timeout=remaining, check=True,
                   stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    analysis = json.loads((out / "analysis.json").read_text(encoding="utf-8"))
    approved = job.get("vocalises", [])
    if approved and include_vocalises(analysis, approved):
        from calibrate import render, save_tracks

        save_tracks(analysis, out)
        if opts.review_all:
            render(analysis, out, mix.stem, mix, out / "lead.wav")
    frames = (out / "preview.bin").read_bytes()
    lrc = (out / "preview.lrc").read_text(encoding="utf-8")
    if (abs(len(frames) - count) > 1 or not any(frames) or len(lrc.encode()) > MAX_LYRICS
            or [r["lines"] for r in rows] != [r["lines"] for r in analysis["rows"]]):
        raise WorkerError("输出长度、歌词内容或口型无效")
    # Alignment warnings are diagnostics. Unscored phrases use the player's
    # fallback mouth cues and need not block the entire recording.
    warnings = sum(bool(r["flags"]) for r in analysis["rows"])
    if warnings or analysis["extra"]:
        print("校准提示：标记行数", warnings, "额外发声区间", len(analysis["extra"]), flush=True)
    perf = analysis.get("performance", {})
    payload = dict(lyrics=lrc, frames=b64encode(frames).decode("ascii"), review=opts.review_all)
    if perf.get("rows") or perf.get("vocalises"):
        payload["performance"] = perf
    # Catch a malformed export locally so the lease can be marked failed.
    validate_result(lyrics.read_bytes(), payload, count, approved)
    return payload


def run_once(client, opts):
    job = client.action("claim")["job"]
    if job is None:
        return "idle"
    validate(job)
    identity = {k: job[k] for k in ("version", "filename", "lease")}
    folder = Path(tempfile.mkdtemp(dir=opts.work, prefix=job["version"][:10] + "-"))
    keep = False
    try:
        try:
            result = process(client, job, opts, folder)
            if time.time() >= job["leaseUntil"]:
                raise WorkerError("任务租约已过期")
            keep = result["review"]
            record = {k: job[k] for k in ("filename", "version", "audioSha256", "lyricsSha256")}
            (folder / "source.json").write_text(json.dumps(record), encoding="utf-8")
        except (Exception, KeyboardInterrupt):
            try:
                failed = client.action("fail", **identity)
                if re.fullmatch("[0-9a-f]{32}", failed["version"]):
                    print("失败版本", failed["version"], flush=True)
            except Exception:
                pass  # If offline, expiry/retry is controlled by the server.
            raise
        # A lost submit ACK may mean success. Do not send a second mutation.
        reply = client.action("submit", **identity, **result)
        status = reply["status"]
        keep = keep or status == "review"
        if (status not in ("active", "review") or (result["review"] and status == "active")
                or not re.fullmatch("[0-9a-f]{32}", reply["version"])):
            raise WorkerError("提交结果需在管理端复核")
        record.update(submittedVersion=reply["version"], status=status)
        (folder / "source.json").write_text(json.dumps(record), encoding="utf-8")
        print("结果版本", reply["version"], flush=True)
        return status
    finally:
        if keep:
            # Keep the original directory because the desk stores absolute URIs.
            print("请本地复听", folder / "studio/index.html", flush=True)
        elif folder.parent == opts.work and not folder.is_symlink():
            shutil.rmtree(folder)


@contextmanager
def exclusive(work):
    # OS locks, released even if the worker crashes. Never steal a stale PID.
    with (work / "worker.lock").open("a+b") as lock:
        try:
            if os.name == "nt":
                import msvcrt

                lock.seek(0)
                msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as exc:
            raise WorkerError("该工作目录已经有校准进程") from exc
        yield


def ready(work, idle_seconds):
    if (work / "PAUSE").exists():
        return False
    if idle_seconds:
        import ctypes

        # LASTINPUTINFO and GetTickCount are both unsigned 32-bit millisecond clocks.
        info = (ctypes.c_uint32 * 2)(8, 0)
        if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
            return False
        now = ctypes.windll.kernel32.GetTickCount()
        return (now - info[1]) % (1 << 32) >= idle_seconds * 1000
    return True


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--api", required=True, help="https://站点/api 或 http://127.0.0.1:端口")
    p.add_argument("--work", required=True, type=Path, help="外部私有目录")
    p.add_argument("--isolate", required=True, type=Path, help="可信本地 isolate.py")
    p.add_argument("--phones", type=Path, help="启用中英和可选日语、粤语逐音素对齐")
    p.add_argument("--model", type=Path, help="可选，本地 Whisper 目录")
    p.add_argument("--language", choices=("en", "ja", "zh"))
    p.add_argument("--ffmpeg", type=Path, help="可选，解码 M4A/AAC 的本地 FFmpeg")
    p.add_argument("--review-all", action="store_true", help="所有结果先复听")
    p.add_argument("--poll", type=int, default=0, help="每轮间隔秒数，至少 30，默认单次")
    p.add_argument("--idle-seconds", type=int, default=0, help="Windows 交互会话空闲秒数")
    opts = p.parse_args(argv)
    if (opts.poll and opts.poll < 30) or opts.idle_seconds < 0:
        p.error("间隔设置无效")
    if opts.idle_seconds and os.name != "nt":
        p.error("空闲检测只支持 Windows")
    if bool(opts.model) != bool(opts.language) or (opts.model and not opts.model.is_dir()):
        p.error("本地模型目录和语言要一起指定")
    if not opts.isolate.is_file() or (opts.ffmpeg and not opts.ffmpeg.is_file()):
        p.error("找不到受信任的本机分离脚本或 FFmpeg")
    if opts.phones:
        opts.phones = opts.phones.resolve()
        if len(opts.phones.parents) < 3 or not all(
            (opts.phones / (lang + ext)).is_file() for lang in ("zh", "en") for ext in (".json", ".onnx")
        ):
            p.error("本机中英文发音模型或词表缺失")
    opts.work = opts.work.resolve()
    if opts.work.is_relative_to(HERE.parents[1]) or any(
        (d / ".git").exists() for d in (opts.work, *opts.work.parents)
    ):
        p.error("工作目录只能位于代码仓库之外")
    opts.work.mkdir(mode=0o700, parents=True, exist_ok=True)
    secret = os.environ.pop(SECRET, None)
    if not secret and sys.stdin.isatty():
        secret = getpass("管理员密钥（不回显） ")
    if not secret:
        p.error("请设置进程环境变量 " + SECRET)
    client = Client(opts.api, secret)
    with exclusive(opts.work):
        while True:
            try:
                state = run_once(client, opts) if ready(opts.work, opts.idle_seconds) else "paused"
                if not opts.poll or state not in ("idle", "paused"):
                    print(state, flush=True)
            except Exception as exc:
                # Never print server-controlled text, HTTP headers, or traceback locals.
                print(str(exc) if isinstance(exc, WorkerError) else type(exc).__name__,
                      file=sys.stderr, flush=True)
                if not opts.poll or isinstance(exc, AuthError):
                    return 1
            if not opts.poll:
                return 0
            time.sleep(opts.poll)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except WorkerError as exc:
        sys.exit(str(exc))
    except KeyboardInterrupt:
        sys.exit(130)
