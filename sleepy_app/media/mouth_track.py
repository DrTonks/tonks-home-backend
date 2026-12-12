"""Bounded, isolated audio analysis. Never import numpy in the HTTP process."""
import os
import subprocess
import sys

FPS = 24
RATE = 12000
HOP = RATE // FPS
MAX_FRAMES = 30 * 60 * FPS
BLOCK = 12 * FPS


def _strength(np, samples):
    """Estimate moving centre-panned voice energy from a short stereo block."""
    # 83 ms Hann windows centred on each 41.7 ms animation frame.
    pad = HOP // 2
    stereo = np.pad(samples, ((pad, pad), (0, 0))).astype(np.float32) / 32768
    window = np.hanning(2 * HOP).astype(np.float32)
    # Analyse mid and side separately. Reject stereo backing and bass/hiss.
    def spectrum(signal):
        windows = np.lib.stride_tricks.sliding_window_view(signal, 2 * HOP)[::HOP]
        return np.abs(np.fft.rfft(windows * window))[:, 13:269] / HOP

    mid = spectrum((stereo[:, 0] + stereo[:, 1]) * .5)
    side = spectrum((stereo[:, 0] - stereo[:, 1]) * .5)
    centre = np.maximum(0, mid - .9 * side)
    # Reduce sustained accompaniment independently in each 12 Hz bin.
    floor = np.quantile(centre, .30, axis=0)
    moving = np.maximum(0, centre - .9 * floor)
    energy = np.linalg.norm(moving, axis=1)
    total = np.linalg.norm(mid + side, axis=1)
    confidence = np.clip((energy / (total + 1e-6) - .16) / .42, 0, 1)
    # Suppress isolated bass notes and cymbal hits without clipping soft vocals.
    presence = np.linalg.norm(moving[:, 24:150], axis=1) / (energy + 1e-6)
    return energy * confidence * np.clip(presence * 4, 0, 1)


def envelope(np, stream):
    """Consume bounded blocks of signed 16-bit stereo PCM, returning 24 Hz bytes."""
    blocks = []
    frame_count = 0
    while data := stream.read(BLOCK * HOP * 4):
        if len(data) % 4:
            raise ValueError("partial sample")
        samples = np.frombuffer(data, dtype="<i2").reshape(-1, 2)
        remainder = len(samples) % HOP
        if remainder:
            samples = np.pad(samples, ((0, HOP - remainder), (0, 0)))
        frame_count += len(samples) // HOP
        if frame_count > MAX_FRAMES:
            raise ValueError("track exceeds 30 minutes")
        blocks.append(_strength(np, samples))
    if not blocks:
        raise ValueError("empty audio")
    power = np.concatenate(blocks)
    quiet, peak = np.quantile(power, (.12, .97))
    floor = max(.001, quiet, peak * .075)
    amplitude = np.clip((power - floor) / max(.008, peak - floor), 0, 1)
    # Bridge individual 42 ms gaps, keeping long silent passages closed.
    smooth = np.convolve(np.pad(amplitude, 1, mode="edge"), [.22, .56, .22], "valid")
    return np.rint(255 * smooth ** .74).astype(np.uint8).tobytes()


def analyse(path):
    if sys.platform.startswith("linux"):
        import resource
        os.nice(12)
        # Per-process bounds inherited by ffmpeg too. All thread pools use one core.
        resource.setrlimit(resource.RLIMIT_AS, (256 << 20, 256 << 20))
        resource.setrlimit(resource.RLIMIT_CPU, (90, 95))
    import imageio_ffmpeg
    import numpy as np

    command = [
        imageio_ffmpeg.get_ffmpeg_exe(), "-nostdin", "-loglevel", "error",
        "-max_alloc", str(32 << 20), "-threads", "1", "-filter_threads", "1",
        "-protocol_whitelist", "file", "-format_whitelist", "mp3,wav,ogg,flac,mov,aac",
        "-i", path, "-map", "0:a:0", "-threads", "1",
        "-ac", "2", "-ar", str(RATE), "-f", "s16le", "pipe:1",
    ]
    with subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as decoder:
        try:
            result = envelope(np, decoder.stdout)
            if decoder.wait():
                raise ValueError("audio decode failed")
            return result
        finally:
            if decoder.poll() is None:
                decoder.kill()


if __name__ == "__main__":
    sys.stdout.buffer.write(analyse(sys.argv[1]))
