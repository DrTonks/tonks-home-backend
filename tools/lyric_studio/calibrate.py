"""Build a standalone, private listening desk. No web server, API or uploads."""

import argparse
from hashlib import sha256
import json
import math
from pathlib import Path

import soundfile as sf

from clocks import metadata, read, transfer
from energy import FPS, STEP, envelope, extras, islands, levels, propose, wave

HERE = Path(__file__).resolve().parent


def separate(mix, script, dest):
    """Optional adapter for the existing local two-pass RoFormer setup."""
    import importlib.util
    import numpy as np
    from scipy.signal import resample_poly

    spec = importlib.util.spec_from_file_location("isolator", script.resolve())
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    x, rate = sf.read(mix, dtype="float32", always_2d=True)
    if x.shape[1] == 1:
        x = x.repeat(2, axis=1)
    if x.shape[1] != 2:
        raise ValueError("只支持单声道或立体声")
    if rate != module.SR:
        x = resample_poly(x, module.SR, rate, axis=0)
    for model, overlap in (("vocals", 2), ("karaoke", 4)):
        x = module.infer(module.build(model), x, overlap)
        if not np.isfinite(x).all() or x.std() < 1e-5:
            raise ValueError("分离结果为空或非有限值")
    mono = x.mean(axis=1)
    sf.write(dest, mono / max(1.0, float(abs(mono).max())), module.SR, subtype="PCM_16")


def analyze(mix, lead, lyrics, guide=None, model=None, language=None):
    mixed, count, rate = levels(mix)
    duration = round(1000 * count / rate)
    rms, _, _ = levels(lead, duration)
    rows = read(lyrics, duration)
    if guide:
        rows = transfer(rows, read(guide, duration))
    hints = [None] * len(rows)
    if model:
        from align_whisper import align

        hints = align(lead, rows, model, language)
    regions = islands(rms)
    if not regions:
        raise ValueError("主唱轨没有检出声音")
    edits = propose(rows, regions, hints, rms)
    tracks = extras(edits, regions, duration)
    frames = math.ceil(count * FPS / rate)
    return dict(
        duration=duration,
        tags=metadata(lyrics),
        rows=edits,
        extra=tracks,
        step=STEP,
        fps=FPS,
        leadWave=wave(rms),
        mixWave=wave(mixed),
        mouth=envelope(rms, frames),
        aligned=sum(bool(h) for h in hints),
        guide=guide.name if guide else None,
        source=lyrics.name,
    )


def stamp(t, srt):
    m, rest = divmod(t, 60000)
    sec, ms = divmod(rest, 1000)
    if srt:
        return f"{m//60:02}:{m%60:02}:{sec:02},{ms:03}"
    return f"[{m:02}:{sec:02}.{ms:03}]"


def save_tracks(data, out):
    srt, lrc, spans = [], ["[tonks-srt:1]", *data.get("tags", [])], []
    rows = data["rows"]
    for i, row in enumerate(rows):
        a, b = row["start"], row["end"]
        following = rows[i + 1]["start"] if i + 1 < len(rows) else data["duration"]
        if not 0 <= a < b <= following:
            raise ValueError(f"第 {i+1} 句越界")
        srt.extend([str(i + 1), stamp(a, True) + " --> " + stamp(b, True), *row["lines"], ""])
        lrc.extend(stamp(a, False) + line for line in row["lines"])
        if b < following or i + 1 == len(rows):
            lrc.append(stamp(b, False))
        spans.append((a, b))
    spans += [(r["start"], r["end"]) for r in data["extra"] if r["enabled"]]
    mask = bytearray(len(data["mouth"]))
    for a, b in spans:
        x, y = math.ceil(a * FPS / 1000), math.ceil(b * FPS / 1000)
        mask[x:y] = bytes(data["mouth"][x:y])
    (out / "preview.srt").write_text("\n".join(srt), encoding="utf-8", newline="\n")
    (out / "preview.lrc").write_text("\n".join(lrc) + "\n", encoding="utf-8", newline="\n")
    (out / "preview.bin").write_bytes(mask)


def render(data, out, title, mix, lead, focus=0):
    # A file:// page can play local media without an HTTP server. No media bytes
    # in the HTML. Include a content ID so an edit file cannot cross recordings.
    ident = sha256(json.dumps(data, sort_keys=True).encode()).hexdigest()
    payload = dict(
        data,
        id=ident,
        title=title,
        mix=mix.resolve().as_uri(),
        lead=lead.resolve().as_uri(),
        focus=round(focus * 1000),
    )
    template = (HERE / "studio.html").read_text(encoding="utf-8")
    script = (HERE / "studio.js").read_text(encoding="utf-8")
    html = template.replace("/*SCRIPT*/", script).replace(
        "/*DATA*/",
        json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("<", r"\u003c"),
    )
    (out / "index.html").write_text(html, encoding="utf-8")
    (out / "analysis.json").write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--lyrics", required=True, type=Path)
    p.add_argument("--mix", required=True, type=Path)
    p.add_argument("--guide", type=Path, help="录音匹配的第二份歌词，提供起点")
    src = p.add_mutually_exclusive_group(required=True)
    src.add_argument("--lead", type=Path)
    src.add_argument("--isolate", type=Path, help="可信本地 isolate.py 路径，需要两套已安装的权重")
    p.add_argument("--model", type=Path)
    p.add_argument("--language", choices=("en", "ja", "zh"))
    p.add_argument("--phones", type=Path, help="本地音素模型目录，支持中英和可选日语")
    p.add_argument("--cantonese", action="store_true", help="按粤语读汉字，仅用于本地指定的录音")
    p.add_argument("--title")
    p.add_argument("--focus", type=float, default=0, help="打开时定位到第几秒")
    p.add_argument("--out", type=Path, required=True, help="新的私有目录")
    args = p.parse_args()
    if args.cantonese and not args.phones:
        p.error("--cantonese 需要 --phones")
    if bool(args.model) != bool(args.language):
        p.error("--model 和 --language 需要一起使用")
    out = args.out.resolve()
    if out.is_relative_to(HERE.parents[1]):
        p.error("请选择仓库外的私有工作目录")
    out.mkdir(parents=True, exist_ok=False)
    lead = args.lead or out / "lead.wav"
    if args.isolate:
        separate(args.mix, args.isolate, lead)
    data = analyze(args.mix, lead, args.lyrics, args.guide, args.model, args.language)
    if args.phones:
        from phonetics import analyze_phones
        analyze_phones(data, lead, args.phones, cantonese=args.cantonese)
    save_tracks(data, out)
    render(data, out, args.title or args.mix.stem, args.mix, lead, args.focus)
    print(
        out / "index.html",
        len(data["rows"]),
        "句，待听",
        sum(bool(r["flags"]) for r in data["rows"]),
    )


if __name__ == "__main__":
    main()
