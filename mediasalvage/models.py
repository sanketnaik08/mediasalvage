"""Data models for scan jobs, devices, and recovered media files."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any, Literal

MediaType = Literal["video", "audio"]
HealthStatus = Literal["healthy", "partial", "corrupted", "unverified"]
JobStatus = Literal["pending", "running", "completed", "cancelled", "failed"]


@dataclass
class DeviceInfo:
    """Represents a detected physical disk, partition, or removable card."""

    path: str
    name: str
    size_bytes: int
    device_type: str
    removable: bool
    model: str = ""
    fstype: str = ""
    mountpoint: str = ""
    label: str = ""
    read_only_hint: str = "Always create an image copy before scanning failing hardware."

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class MediaMetadata:
    """Decoded media properties extracted by PyAV validation."""

    container: str = ""
    duration_sec: float | None = None
    video_codec: str = ""
    width: int | None = None
    height: int | None = None
    fps: float | None = None
    audio_codec: str = ""
    sample_rate: int | None = None
    channels: int | None = None
    bitrate: int | None = None
    decoded_frames: int = 0
    error_detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RecoveredFile:
    """Metadata for a single carved and inspected video/audio file."""

    id: str
    job_id: str
    filename: str
    file_path: str
    extension: str
    mime_type: str
    media_type: MediaType
    offset_bytes: int
    size_bytes: int
    sha256: str
    confidence: float
    health: HealthStatus
    is_duplicate: bool = False
    duplicate_of: str | None = None
    recovery_notes: str = ""
    thumbnail_path: str | None = None
    waveform_peaks: list[float] = field(default_factory=list)
    metadata: MediaMetadata = field(default_factory=MediaMetadata)

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["offset_hex"] = f"0x{self.offset_bytes:010X}"
        return data


@dataclass
class ScanConfig:
    """Configuration for a carving scan job."""

    source_path: str
    output_dir: str
    formats: list[str] = field(default_factory=list)  # empty means all video + audio
    max_file_size_mb: int = 4096
    min_file_size_bytes: int = 4096
    chunk_size_mb: int = 16
    deduplicate: bool = True
    verify_media: bool = True
    sector_aligned_only: bool = False
    sector_size: int = 512

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ScanJob:
    """Tracks state and progress of a recovery scan or imaging job."""

    id: str
    kind: Literal["scan", "image"]
    source_path: str
    output_path: str
    status: JobStatus = "pending"
    total_bytes: int = 0
    processed_bytes: int = 0
    recovered_count: int = 0
    healthy_count: int = 0
    partial_count: int = 0
    corrupted_count: int = 0
    duplicate_count: int = 0
    bad_sectors: int = 0
    started_at: str = ""
    finished_at: str = ""
    error_message: str = ""
    current_offset: int = 0
    formats: list[str] = field(default_factory=list)
    speed_mb_s: float = 0.0

    @property
    def progress_pct(self) -> float:
        if self.total_bytes <= 0:
            return 0.0
        return min(100.0, round((self.processed_bytes / self.total_bytes) * 100.0, 2))

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["progress_pct"] = self.progress_pct
        return data
