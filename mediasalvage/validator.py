"""Media verification, metadata extraction, video thumbnails, and audio waveforms."""

from __future__ import annotations

import logging
from pathlib import Path

from mediasalvage.models import HealthStatus, MediaMetadata

logger = logging.getLogger(__name__)

try:
    import av  # type: ignore
    from PIL import Image  # type: ignore

    HAS_PYAV = True
except Exception:  # pragma: no cover - fallback when PyAV is unavailable
    av = None
    Image = None
    HAS_PYAV = False


def inspect_media(
    file_path: str | Path,
    media_type: str,
    thumbnail_dir: str | Path | None = None,
    file_id: str | None = None,
) -> tuple[HealthStatus, MediaMetadata, str | None, list[float]]:
    """Inspect a carved video/audio file using PyAV and classify its playability.

    Returns (health_status, metadata, thumbnail_path, waveform_peaks).
    """
    meta = MediaMetadata()
    if not HAS_PYAV:
        meta.error_detail = "PyAV not installed; structural carving confidence used."
        return "unverified", meta, None, []

    path = Path(file_path)
    thumb_path: str | None = None
    waveform: list[float] = []
    decoded_video = 0
    decoded_audio = 0
    decode_errors = 0

    try:
        with av.open(str(path), mode="r") as container:
            meta.container = container.format.name or ""
            if container.duration is not None:
                meta.duration_sec = round(float(container.duration) / av.time_base, 3)
            if container.bit_rate:
                meta.bitrate = int(container.bit_rate)

            v_stream = next((s for s in container.streams if s.type == "video"), None)
            a_stream = next((s for s in container.streams if s.type == "audio"), None)

            if v_stream is not None:
                meta.video_codec = v_stream.codec_context.name or ""
                meta.width = v_stream.codec_context.width or None
                meta.height = v_stream.codec_context.height or None
                if v_stream.average_rate is not None:
                    meta.fps = round(float(v_stream.average_rate), 3)

            if a_stream is not None:
                meta.audio_codec = a_stream.codec_context.name or ""
                meta.sample_rate = a_stream.codec_context.sample_rate or None
                meta.channels = a_stream.codec_context.channels or None

            # Attempt lightweight frame decoding to confirm real recoverability
            if v_stream is not None and media_type == "video":
                try:
                    for frame in container.decode(video=0):
                        decoded_video += 1
                        if (
                            decoded_video == 1
                            and thumbnail_dir is not None
                            and file_id
                            and Image is not None
                        ):
                            out_dir = Path(thumbnail_dir)
                            out_dir.mkdir(parents=True, exist_ok=True)
                            tpath = out_dir / f"{file_id}.jpg"
                            img = frame.to_image()
                            img.thumbnail((480, 270))
                            img.save(tpath, format="JPEG", quality=82)
                            thumb_path = str(tpath)
                        if decoded_video >= 15:
                            break
                except Exception as exc:
                    decode_errors += 1
                    meta.error_detail = f"Video decode issue: {exc}"

            if a_stream is not None and (media_type == "audio" or decoded_video == 0):
                if decoded_video > 0:
                    try:
                        container.seek(0)
                    except Exception:
                        pass
                peak_buckets: list[float] = []
                try:
                    for frame in container.decode(audio=0):
                        decoded_audio += 1
                        if media_type == "audio" and len(peak_buckets) < 256:
                            peak_buckets.append(_compute_frame_peak(frame))
                        if decoded_audio >= 60:
                            break
                except Exception as exc:
                    decode_errors += 1
                    if not meta.error_detail:
                        meta.error_detail = f"Audio decode issue: {exc}"

                if peak_buckets:
                    waveform = _downsample_peaks(peak_buckets, 48)

    except Exception as exc:
        meta.error_detail = str(exc)
        return "corrupted", meta, None, []

    meta.decoded_frames = decoded_video + decoded_audio
    if decoded_video > 0 or decoded_audio > 0:
        health: HealthStatus = "partial" if decode_errors > 0 else "healthy"
    elif meta.video_codec or meta.audio_codec:
        health = "partial"
    else:
        health = "corrupted"

    return health, meta, thumb_path, waveform


def _compute_frame_peak(frame) -> float:
    """Compute normalized peak amplitude [0.0, 1.0] from an AV AudioFrame without numpy."""
    import array

    if not frame.planes:
        return 0.0
    raw = bytes(frame.planes[0])
    if not raw:
        return 0.0
    fmt = frame.format.name if frame.format else ""
    try:
        if fmt.startswith("fltp") or fmt.startswith("flt"):
            arr = array.array("f")
            usable = len(raw) - (len(raw) % 4)
            arr.frombytes(raw[:usable])
            step = max(1, len(arr) // 256)
            return min(1.0, max(abs(x) for x in arr[::step])) if arr else 0.0
        if fmt.startswith("s16"):
            arr = array.array("h")
            usable = len(raw) - (len(raw) % 2)
            arr.frombytes(raw[:usable])
            step = max(1, len(arr) // 256)
            return min(1.0, max(abs(x) for x in arr[::step]) / 32768.0) if arr else 0.0
        if fmt.startswith("s32"):
            arr = array.array("i")
            usable = len(raw) - (len(raw) % 4)
            arr.frombytes(raw[:usable])
            step = max(1, len(arr) // 256)
            return min(1.0, max(abs(x) for x in arr[::step]) / 2147483648.0) if arr else 0.0
        if fmt.startswith("u8"):
            step = max(1, len(raw) // 256)
            return min(1.0, max(abs(b - 128) for b in raw[::step]) / 128.0)
    except Exception:
        return 0.5
    return 0.5


def _downsample_peaks(values: list[float], target: int) -> list[float]:
    if not values:
        return []
    if len(values) <= target:
        return [round(v, 3) for v in values]
    step = len(values) / target
    out: list[float] = []
    for i in range(target):
        start = int(i * step)
        end = max(start + 1, int((i + 1) * step))
        segment = values[start:end]
        out.append(round(max(segment), 3))
    return out
