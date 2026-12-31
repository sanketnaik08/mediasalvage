"""Generate a realistic simulated formatted/corrupted SD card disk image with real media."""

from __future__ import annotations

import io
import math
import os
import random
import struct
import tempfile
import wave
from fractions import Fraction
from pathlib import Path

from mediasalvage.validator import HAS_PYAV

if HAS_PYAV:
    import av  # type: ignore
    from PIL import Image, ImageDraw  # type: ignore


def _make_wav_bytes(freq_hz: float = 440.0, duration_sec: float = 2.0, sample_rate: int = 44100) -> bytes:
    """Synthesize a clean stereo WAV chord with smooth fade-in/fade-out."""
    buf = io.BytesIO()
    n_samples = int(duration_sec * sample_rate)
    freqs = (freq_hz, freq_hz * 1.25, freq_hz * 1.5)
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(2)
        wf.setsampwidth(2)
        wf.setframerate(sample_rate)
        frames = bytearray()
        for i in range(n_samples):
            t = i / sample_rate
            env = min(1.0, t / 0.08, (duration_sec - t) / 0.15)
            left = sum(math.sin(2.0 * math.pi * f * t) for f in freqs) / len(freqs)
            right = sum(math.sin(2.0 * math.pi * (f * 1.003) * t) for f in freqs) / len(freqs)
            s_l = int(max(-1.0, min(1.0, left * env * 0.45)) * 32767)
            s_r = int(max(-1.0, min(1.0, right * env * 0.45)) * 32767)
            frames.extend(struct.pack("<hh", s_l, s_r))
        wf.writeframes(bytes(frames))
    return buf.getvalue()


def _make_synthetic_video(path: Path, container_fmt: str, codec_name: str, width: int = 320, height: int = 240, fps: int = 12, duration_sec: int = 2, accent: tuple[int, int, int] = (56, 128, 224)) -> bool:
    if not HAS_PYAV:
        return False
    try:
        with av.open(str(path), mode="w", format=container_fmt) as container:
            stream = container.add_stream(codec_name, rate=fps)
            stream.width = width
            stream.height = height
            stream.pix_fmt = "yuv420p"
            total_frames = fps * duration_sec
            for i in range(total_frames):
                img = Image.new("RGB", (width, height), (20, 26, 36))
                draw = ImageDraw.Draw(img)
                # Subtle moving horizontal bars & frame indicator
                bar_x = int((i / max(1, total_frames - 1)) * (width - 60))
                draw.rectangle([20, 32, width - 20, height - 32], outline=(70, 86, 110), width=2)
                draw.rectangle([bar_x, 86, bar_x + 56, 154], fill=accent)
                draw.ellipse([width // 2 - 22, height // 2 - 22, width // 2 + 22, height // 2 + 22], outline=(225, 232, 240), width=3)
                draw.text((28, 42), f"SALVAGE {container_fmt.upper()}  F{i+1:02d}/{total_frames:02d}", fill=(225, 232, 240))
                frame = av.VideoFrame.from_image(img)
                frame.pts = i
                frame.time_base = Fraction(1, fps)
                for pkt in stream.encode(frame):
                    container.mux(pkt)
            for pkt in stream.encode():
                container.mux(pkt)
        return path.exists() and path.stat().st_size > 256
    except Exception:
        return False


def _make_synthetic_audio(path: Path, container_fmt: str, codec_name: str, freq_hz: float = 523.25, duration_sec: float = 2.0) -> bool:
    if not HAS_PYAV:
        return False
    try:
        sample_rate = 44100
        with av.open(str(path), mode="w", format=container_fmt) as container:
            stream = container.add_stream(codec_name, rate=sample_rate)
            # Generate pcm samples in chunks of 1024
            import array
            chunk_size = 1024
            total = int(sample_rate * duration_sec)
            pts = 0
            for start in range(0, total, chunk_size):
                count = min(chunk_size, total - start)
                samples = array.array("h")
                for j in range(count):
                    t = (start + j) / sample_rate
                    env = min(1.0, t / 0.06, (duration_sec - t) / 0.12)
                    val = 0.5 * math.sin(2.0 * math.pi * freq_hz * t) + 0.3 * math.sin(2.0 * math.pi * freq_hz * 1.5 * t)
                    samples.append(int(max(-1.0, min(1.0, val * env * 0.5)) * 32767))
                raw = samples.tobytes()
                fmt = "s16"
                layout = "mono"
                frame = av.AudioFrame(format=fmt, layout=layout, samples=count)
                frame.sample_rate = sample_rate
                frame.planes[0].update(raw)
                frame.pts = pts
                pts += count
                for pkt in stream.encode(frame):
                    container.mux(pkt)
            for pkt in stream.encode():
                container.mux(pkt)
        return path.exists() and path.stat().st_size > 256
    except Exception:
        return False


def _align(buf: bytearray, alignment: int = 512) -> None:
    rem = len(buf) % alignment
    if rem:
        buf.extend(b"\x00" * (alignment - rem))


def generate_demo_image(output_path: str | Path, seed: int = 42) -> dict:
    """Create a simulated corrupted/formatted memory card .img containing real video & audio."""
    out = Path(output_path).resolve()
    out.parent.mkdir(parents=True, exist_ok=True)
    rng = random.Random(seed)
    embedded: list[dict] = []

    image = bytearray()
    # Simulated wiped FAT32/exFAT header (corrupted boot sector + zeroed allocation table)
    boot_sector = bytearray(b"CORRUPTED_FAT_FS" + rng.randbytes(496))
    image.extend(boot_sector)
    image.extend(b"\x00" * (64 * 1024))  # wiped FAT region

    with tempfile.TemporaryDirectory() as tmp:
        tmp_dir = Path(tmp)

        # 1. Real MP4 video
        mp4_path = tmp_dir / "clip.mp4"
        mp4_ok = _make_synthetic_video(mp4_path, "mp4", "libx264", accent=(45, 136, 226))
        if not mp4_ok:
            mp4_ok = _make_synthetic_video(mp4_path, "mp4", "mpeg4", accent=(45, 136, 226))
        if mp4_ok:
            _align(image, 4096)
            data = mp4_path.read_bytes()
            embedded.append({"kind": "video", "format": "mp4", "offset": len(image), "size": len(data), "label": "Healthy MP4 clip"})
            image.extend(data)
            image.extend(rng.randbytes(16 * 1024))

            # Truncated copy of MP4 simulating partial overwrite during reformat
            _align(image, 4096)
            trunc = data[: max(1024, int(len(data) * 0.45))]
            embedded.append({"kind": "video", "format": "mp4", "offset": len(image), "size": len(trunc), "label": "Truncated/damaged MP4 clip"})
            image.extend(trunc)
            image.extend(b"\x00" * (32 * 1024))

        # 2. Real WAV audio (+ duplicate later to showcase SHA-256 deduplication)
        wav_data = _make_wav_bytes(freq_hz=392.0, duration_sec=2.0)
        _align(image, 4096)
        embedded.append({"kind": "audio", "format": "wav", "offset": len(image), "size": len(wav_data), "label": "Healthy WAV recording"})
        image.extend(wav_data)
        image.extend(rng.randbytes(24 * 1024))

        # 3. Real MKV video
        mkv_path = tmp_dir / "clip.mkv"
        if _make_synthetic_video(mkv_path, "matroska", "mpeg4", duration_sec=2, accent=(46, 178, 128)):
            _align(image, 4096)
            data = mkv_path.read_bytes()
            embedded.append({"kind": "video", "format": "mkv", "offset": len(image), "size": len(data), "label": "Healthy MKV clip"})
            image.extend(data)
            image.extend(b"\x00" * (32 * 1024))

        # 4. Real AVI video
        avi_path = tmp_dir / "clip.avi"
        if _make_synthetic_video(avi_path, "avi", "mpeg4", duration_sec=2, accent=(224, 152, 56)):
            _align(image, 4096)
            data = avi_path.read_bytes()
            embedded.append({"kind": "video", "format": "avi", "offset": len(image), "size": len(data), "label": "Healthy AVI clip"})
            image.extend(data)
            image.extend(rng.randbytes(16 * 1024))

        # 5. Real MP3 audio
        mp3_path = tmp_dir / "track.mp3"
        if _make_synthetic_audio(mp3_path, "mp3", "libmp3lame", freq_hz=523.25, duration_sec=2.0):
            _align(image, 4096)
            data = mp3_path.read_bytes()
            embedded.append({"kind": "audio", "format": "mp3", "offset": len(image), "size": len(data), "label": "Healthy MP3 audio"})
            image.extend(data)
            image.extend(b"\x00" * (24 * 1024))

        # 6. Real FLAC audio
        flac_path = tmp_dir / "voice.flac"
        if _make_synthetic_audio(flac_path, "flac", "flac", freq_hz=440.0, duration_sec=2.0):
            _align(image, 4096)
            data = flac_path.read_bytes()
            embedded.append({"kind": "audio", "format": "flac", "offset": len(image), "size": len(data), "label": "Healthy FLAC audio"})
            image.extend(data)
            image.extend(b"\x00" * (40 * 1024))

        # 7. Real OGG audio
        ogg_path = tmp_dir / "memo.ogg"
        if _make_synthetic_audio(ogg_path, "ogg", "libvorbis", freq_hz=659.25, duration_sec=2.0):
            _align(image, 4096)
            data = ogg_path.read_bytes()
            embedded.append({"kind": "audio", "format": "ogg", "offset": len(image), "size": len(data), "label": "Healthy OGG audio"})
            image.extend(data)
            image.extend(rng.randbytes(16 * 1024))

        # 8. Duplicate WAV audio copy at a later sector (demonstrates SHA-256 deduplication)
        _align(image, 4096)
        embedded.append({"kind": "audio", "format": "wav", "offset": len(image), "size": len(wav_data), "label": "Duplicate WAV copy"})
        image.extend(wav_data)

    # Trailing wiped unallocated space
    image.extend(b"\x00" * (48 * 1024))
    out.write_bytes(image)

    return {
        "image_path": str(out),
        "size_bytes": len(image),
        "embedded_count": len(embedded),
        "embedded": embedded,
    }
