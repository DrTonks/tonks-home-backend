"""Optional offline alignment hints for existing lyric lines. No ASR or downloads."""

from __future__ import annotations

import json
from pathlib import Path


def _assets(model: Path) -> Path:
    for name in ("config.json", "preprocessor_config.json", "model.safetensors"):
        if not (model / name).is_file():
            raise FileNotFoundError(model / name)
    # The audio lab keeps text assets separate from the read-only voice model.
    candidates = [model]
    if len(model.parents) >= 4:
        candidates.append(model.parents[3] / "cache" / "whisper-small-lyric-text")
    for directory in candidates:
        if all(
            (directory / file).is_file() for file in ("tokenizer.json", "generation_config.json")
        ):
            return directory
    raise FileNotFoundError("Whisper 缺少本地 tokenizer.json 或 generation_config.json")


def _dtw(scores):
    """Max-score monotone path assigning at least one 20 ms frame to each token."""
    import numpy as np

    tokens, frames = scores.shape
    if frames < tokens or not np.isfinite(scores).all():
        return None
    # Each token can span any contiguous positive number of frames. Prefix
    # maxima evaluate all possible preceding boundaries in O(tokens * frames).
    cost = np.full((tokens + 1, frames + 1), -np.inf)
    cost[0, 0] = 0
    for i, row in enumerate(scores, 1):
        summed = np.cumsum(row, dtype=np.float64)
        cost[i, 1:] = summed + np.maximum.accumulate(cost[i - 1, :-1] - np.r_[0, summed[:-1]])
    edges = [frames]
    for i in range(tokens, 0, -1):
        end = edges[-1]
        back = np.cumsum(scores[i - 1, :end][::-1], dtype=np.float64)[::-1]
        edges.append(int(np.argmax(back + cost[i - 1, :end])))
    return np.array(edges[::-1])


def _groups(lines, limit):
    """Keep complete lines in Whisper's 30 s audio and decoder context."""
    group, count = [], 0
    for line in lines:
        _, start, end, ids = line
        if group and (
            start - group[0][1] >= 20_000
            or end - group[0][1] > 27_500
            or start - group[-1][1] >= 9_000
            or start - group[-1][2] > 500
            or count + len(ids) > limit
        ):
            yield group
            group, count = [], 0
        if len(ids) <= limit:
            group.append(line)
            count += len(ids)
    if group:
        yield group


def _attention(model, extractor, heads, signal, ids):
    import torch

    features = extractor(signal, sampling_rate=16000, return_tensors="pt").input_features
    encoded = model.encoder(features.to(device=model.device, dtype=model.dtype)).last_hidden_state
    decoded = model.decoder(
        input_ids=torch.tensor([ids], device=model.device),
        encoder_hidden_states=encoded,
        use_cache=False,
        output_attentions=True,
    )
    # Only the alignment heads and actual audio frames count. Padding to 30 s
    # would otherwise move the final lyric into silence.
    weights = torch.stack(
        [decoded.cross_attentions[layer][0, head, :, : len(signal) // 320] for layer, head in heads]
    ).float()
    std, mean = torch.std_mean(weights, dim=1, keepdim=True)
    normalized = (weights - mean) / std.clamp_min(1e-8)
    return normalized.unfold(-1, 7, 1).median(dim=-1).values.mean(dim=0).cpu().numpy()


def _has_support(segment):
    """Reject a silent tail or a gap bridged all the way to the next voice."""
    import numpy as np

    peaks = np.max(np.abs(segment.reshape(-1, 320)), axis=1)
    peak = peaks.max()
    if peak < 1e-5:
        return False
    voiced = np.flatnonzero(peaks >= peak * 0.01)
    return bool(len(voiced) and len(peaks) - voiced[-1] <= 50 and not np.any(np.diff(voiced) > 100))


def align(
    lead_path: Path, rows: list[dict], model_path: Path, language: str
) -> list[tuple[int, int] | None]:
    """Return raw DTW millisecond hints in input order, leaving uncertain rows empty.

    Only an explicit call loads dependencies or weights. The input LRC text and
    audio are read-only. A missing local model raises before opening the audio.
    """
    if language not in ("en", "ja", "zh"):
        raise ValueError("Whisper 歌词对齐仅支持 en、ja 和 zh")
    if not rows:
        return []
    model_path = Path(model_path).resolve()
    assets = _assets(model_path)
    config = json.loads((assets / "generation_config.json").read_text(encoding="utf-8"))

    import numpy as np
    import soundfile as sf
    import torch
    from scipy.signal import resample_poly
    from tokenizers import Tokenizer
    from transformers import WhisperFeatureExtractor, WhisperModel

    audio, rate = sf.read(lead_path, dtype="float32", always_2d=True)
    result: list[tuple[int, int] | None] = [None] * len(rows)
    if not len(audio):
        return result
    audio = resample_poly(audio.mean(axis=1), 16000, rate)
    duration = len(audio) // 16
    tokenizer = Tokenizer.from_file(str(assets / "tokenizer.json"))
    # A punctuation token absorbs the leading context and each inter-line gap.
    # The decoder predicts the next token, so its attention index is one earlier.
    period = tokenizer.token_to_id(".")
    prefix = [
        config["decoder_start_token_id"],
        config["lang_to_id"][f"<|{language}|>"],
        config["task_to_id"]["transcribe"],
        config["no_timestamps_token_id"],
        period,
    ]
    lines = []
    for i, row in enumerate(rows):
        start, end = max(0, int(row["start"])), min(duration, int(row["end"]))
        original = row["text"] if "text" in row else row["lines"][0]
        text = original.strip().rstrip(".!?。！？").strip()
        if not text or end - start < 240 or np.max(np.abs(audio[start * 16 : end * 16])) < 1e-5:
            continue
        tokens = tokenizer.encode(
            (" " if language == "en" else "") + text, add_special_tokens=False
        ).ids
        if tokens and max(tokens) < config["eos_token_id"]:
            lines.append((i, start, end, tokens + [period]))
    if not lines:
        return result

    extractor = WhisperFeatureExtractor.from_pretrained(str(model_path), local_files_only=True)
    device = "cuda" if torch.cuda.is_available() else "cpu"
    model = (
        WhisperModel.from_pretrained(
            str(model_path),
            local_files_only=True,
            use_safetensors=True,
            attn_implementation="eager",
            torch_dtype=torch.float16 if device == "cuda" else torch.float32,
        )
        .to(device)
        .eval()
    )
    limit = model.config.max_target_positions - len(prefix) - 2
    with torch.inference_mode():
        for group in _groups(lines, limit):
            offset = max(0, group[0][1] - 1000)
            stop = min(duration, offset + 29_500, group[-1][2] + 80)
            signal = audio[offset * 16 : stop * 16]
            ids = prefix.copy()
            for _, _, _, tokens in group:
                ids.extend(tokens)
            # Reserve one more boundary token for the final instrumental tail.
            ids.extend([period, config["eos_token_id"]])
            if len(signal) // 320 < len(ids) + 6:
                continue
            scores = _attention(model, extractor, config["alignment_heads"], signal, ids)
            edges = _dtw(scores)
            if edges is None:
                continue
            # Seven-frame median filtering drops three frames at either edge.
            ms = offset + 60 + 20 * edges
            first = len(prefix) - 1
            for index, hint, ceiling, tokens in group:
                last = first + len(tokens)
                start, end = int(ms[first]), int(ms[last])
                peaks = scores[first : last - 1].argmax(axis=1)
                supported = (peaks >= edges[first : last - 1] - 30) & (
                    peaks <= edges[first + 1 : last] + 30
                )
                first = last
                if abs(start - hint) > 1250 or end > ceiling + 1250 or end - start < 240:
                    continue
                if supported.mean() < 0.6 or (stop < ceiling and end >= stop - 300):
                    continue
                # Never move a DTW edge to fit a silence. Drop unsupported
                # tails and let the caller use its own acoustic estimate.
                if not _has_support(audio[start * 16 : end * 16]):
                    continue
                result[index] = (start, end)
    return result
