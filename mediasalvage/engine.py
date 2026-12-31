"""Chunked streaming video/audio carving engine with SQLite catalog and manifest export."""

from __future__ import annotations

import csv
import hashlib
import json
import os
import sqlite3
import threading
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from mediasalvage.devices import ensure_safe_output_path, get_source_size
from mediasalvage.models import MediaMetadata, RecoveredFile, ScanConfig, ScanJob
from mediasalvage.signatures import HEADER_REGEX, PARSERS, SUPPORTED_FORMATS
from mediasalvage.validator import inspect_media


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


class RecoveryCatalog:
    """SQLite persistence layer for recovery jobs and carved media metadata."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=30.0)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_schema(self) -> None:
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS jobs (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    source_path TEXT NOT NULL,
                    output_path TEXT NOT NULL,
                    status TEXT NOT NULL,
                    total_bytes INTEGER DEFAULT 0,
                    processed_bytes INTEGER DEFAULT 0,
                    recovered_count INTEGER DEFAULT 0,
                    healthy_count INTEGER DEFAULT 0,
                    partial_count INTEGER DEFAULT 0,
                    corrupted_count INTEGER DEFAULT 0,
                    duplicate_count INTEGER DEFAULT 0,
                    bad_sectors INTEGER DEFAULT 0,
                    started_at TEXT DEFAULT '',
                    finished_at TEXT DEFAULT '',
                    error_message TEXT DEFAULT '',
                    current_offset INTEGER DEFAULT 0,
                    formats_json TEXT DEFAULT '[]',
                    speed_mb_s REAL DEFAULT 0.0
                );

                CREATE TABLE IF NOT EXISTS recovered_files (
                    id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    filename TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    extension TEXT NOT NULL,
                    mime_type TEXT NOT NULL,
                    media_type TEXT NOT NULL,
                    offset_bytes INTEGER NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    sha256 TEXT NOT NULL,
                    confidence REAL NOT NULL,
                    health TEXT NOT NULL,
                    is_duplicate INTEGER DEFAULT 0,
                    duplicate_of TEXT,
                    recovery_notes TEXT DEFAULT '',
                    thumbnail_path TEXT,
                    waveform_json TEXT DEFAULT '[]',
                    metadata_json TEXT DEFAULT '{}',
                    FOREIGN KEY (job_id) REFERENCES jobs(id)
                );

                CREATE INDEX IF NOT EXISTS idx_files_job ON recovered_files(job_id);
                CREATE INDEX IF NOT EXISTS idx_files_sha ON recovered_files(sha256);
                """
            )

    def upsert_job(self, job: ScanJob) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO jobs (
                    id, kind, source_path, output_path, status, total_bytes, processed_bytes,
                    recovered_count, healthy_count, partial_count, corrupted_count, duplicate_count,
                    bad_sectors, started_at, finished_at, error_message, current_offset,
                    formats_json, speed_mb_s
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status=excluded.status,
                    total_bytes=excluded.total_bytes,
                    processed_bytes=excluded.processed_bytes,
                    recovered_count=excluded.recovered_count,
                    healthy_count=excluded.healthy_count,
                    partial_count=excluded.partial_count,
                    corrupted_count=excluded.corrupted_count,
                    duplicate_count=excluded.duplicate_count,
                    bad_sectors=excluded.bad_sectors,
                    started_at=excluded.started_at,
                    finished_at=excluded.finished_at,
                    error_message=excluded.error_message,
                    current_offset=excluded.current_offset,
                    formats_json=excluded.formats_json,
                    speed_mb_s=excluded.speed_mb_s
                """,
                (
                    job.id,
                    job.kind,
                    job.source_path,
                    job.output_path,
                    job.status,
                    job.total_bytes,
                    job.processed_bytes,
                    job.recovered_count,
                    job.healthy_count,
                    job.partial_count,
                    job.corrupted_count,
                    job.duplicate_count,
                    job.bad_sectors,
                    job.started_at,
                    job.finished_at,
                    job.error_message,
                    job.current_offset,
                    json.dumps(job.formats),
                    job.speed_mb_s,
                ),
            )

    def list_jobs(self) -> list[ScanJob]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM jobs ORDER BY started_at DESC").fetchall()
        return [self._row_to_job(r) for r in rows]

    def get_job(self, job_id: str) -> ScanJob | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        return self._row_to_job(row) if row else None

    def insert_file(self, rf: RecoveredFile) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO recovered_files (
                    id, job_id, filename, file_path, extension, mime_type, media_type,
                    offset_bytes, size_bytes, sha256, confidence, health, is_duplicate,
                    duplicate_of, recovery_notes, thumbnail_path, waveform_json, metadata_json
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    rf.id,
                    rf.job_id,
                    rf.filename,
                    rf.file_path,
                    rf.extension,
                    rf.mime_type,
                    rf.media_type,
                    rf.offset_bytes,
                    rf.size_bytes,
                    rf.sha256,
                    rf.confidence,
                    rf.health,
                    int(rf.is_duplicate),
                    rf.duplicate_of,
                    rf.recovery_notes,
                    rf.thumbnail_path,
                    json.dumps(rf.waveform_peaks),
                    json.dumps(rf.metadata.to_dict()),
                ),
            )

    def list_files(
        self,
        job_id: str | None = None,
        media_type: str | None = None,
        health: str | None = None,
        extension: str | None = None,
        hide_duplicates: bool = False,
    ) -> list[RecoveredFile]:
        clauses: list[str] = []
        params: list[object] = []
        if job_id:
            clauses.append("job_id = ?")
            params.append(job_id)
        if media_type and media_type != "all":
            clauses.append("media_type = ?")
            params.append(media_type)
        if health and health != "all":
            clauses.append("health = ?")
            params.append(health)
        if extension and extension != "all":
            clauses.append("extension = ?")
            params.append(extension.lower().lstrip("."))
        if hide_duplicates:
            clauses.append("is_duplicate = 0")
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        sql = f"SELECT * FROM recovered_files {where} ORDER BY offset_bytes ASC"
        with self._lock, self._connect() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [self._row_to_file(r) for r in rows]

    def get_file(self, file_id: str) -> RecoveredFile | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM recovered_files WHERE id = ?", (file_id,)).fetchone()
        return self._row_to_file(row) if row else None

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> ScanJob:
        return ScanJob(
            id=row["id"],
            kind=row["kind"],
            source_path=row["source_path"],
            output_path=row["output_path"],
            status=row["status"],
            total_bytes=row["total_bytes"],
            processed_bytes=row["processed_bytes"],
            recovered_count=row["recovered_count"],
            healthy_count=row["healthy_count"],
            partial_count=row["partial_count"],
            corrupted_count=row["corrupted_count"],
            duplicate_count=row["duplicate_count"],
            bad_sectors=row["bad_sectors"],
            started_at=row["started_at"],
            finished_at=row["finished_at"],
            error_message=row["error_message"],
            current_offset=row["current_offset"],
            formats=json.loads(row["formats_json"] or "[]"),
            speed_mb_s=row["speed_mb_s"],
        )

    @staticmethod
    def _row_to_file(row: sqlite3.Row) -> RecoveredFile:
        meta_raw = json.loads(row["metadata_json"] or "{}")
        return RecoveredFile(
            id=row["id"],
            job_id=row["job_id"],
            filename=row["filename"],
            file_path=row["file_path"],
            extension=row["extension"],
            mime_type=row["mime_type"],
            media_type=row["media_type"],
            offset_bytes=row["offset_bytes"],
            size_bytes=row["size_bytes"],
            sha256=row["sha256"],
            confidence=row["confidence"],
            health=row["health"],
            is_duplicate=bool(row["is_duplicate"]),
            duplicate_of=row["duplicate_of"],
            recovery_notes=row["recovery_notes"] or "",
            thumbnail_path=row["thumbnail_path"],
            waveform_peaks=json.loads(row["waveform_json"] or "[]"),
            metadata=MediaMetadata(**meta_raw),
        )


def _extract_slice_and_hash(
    fh,
    offset: int,
    size: int,
    dest_path: Path,
    copy_block_size: int = 1024 * 1024,
) -> tuple[int, str]:
    """Read [offset, offset+size) from source stream, save to dest_path, return (bytes_written, sha256)."""
    sha = hashlib.sha256()
    written = 0
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    fh.seek(offset)
    with open(dest_path, "wb") as out:
        remaining = size
        while remaining > 0:
            data = fh.read(min(copy_block_size, remaining))
            if not data:
                break
            out.write(data)
            sha.update(data)
            written += len(data)
            remaining -= len(data)
    return written, sha.hexdigest()


def export_manifest(job: ScanJob, files: list[RecoveredFile], out_dir: str | Path) -> tuple[str, str]:
    """Export JSON and CSV forensic manifests with offsets, SHA-256 hashes, and playability."""
    target = Path(out_dir)
    target.mkdir(parents=True, exist_ok=True)
    json_path = target / "manifest.json"
    csv_path = target / "manifest.csv"

    payload = {
        "job": job.to_dict(),
        "files": [f.to_dict() for f in files],
    }
    json_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")

    with open(csv_path, "w", newline="", encoding="utf-8") as cf:
        writer = csv.writer(cf)
        writer.writerow(
            [
                "id",
                "filename",
                "media_type",
                "extension",
                "offset_hex",
                "offset_bytes",
                "size_bytes",
                "health",
                "confidence",
                "duration_sec",
                "video_codec",
                "resolution",
                "audio_codec",
                "sample_rate",
                "sha256",
                "is_duplicate",
                "recovery_notes",
            ]
        )
        for rf in files:
            res = (
                f"{rf.metadata.width}x{rf.metadata.height}"
                if rf.metadata.width and rf.metadata.height
                else ""
            )
            writer.writerow(
                [
                    rf.id,
                    rf.filename,
                    rf.media_type,
                    rf.extension,
                    f"0x{rf.offset_bytes:010X}",
                    rf.offset_bytes,
                    rf.size_bytes,
                    rf.health,
                    round(rf.confidence, 3),
                    rf.metadata.duration_sec or "",
                    rf.metadata.video_codec,
                    res,
                    rf.metadata.audio_codec,
                    rf.metadata.sample_rate or "",
                    rf.sha256,
                    rf.is_duplicate,
                    rf.recovery_notes,
                ]
            )

    return str(json_path), str(csv_path)


class CarvingEngine:
    """Streaming, read-only video & audio file carver for disk images and block devices."""

    OVERLAP_BYTES = 64

    def __init__(self, catalog: RecoveryCatalog | None = None) -> None:
        self.catalog = catalog

    def scan(
        self,
        config: ScanConfig,
        *,
        job_id: str | None = None,
        progress_cb: Callable[[ScanJob, RecoveredFile | None], None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[ScanJob, list[RecoveredFile]]:
        ensure_safe_output_path(config.source_path, config.output_dir)

        enabled_formats = {
            f.lower().lstrip(".")
            for f in (config.formats or SUPPORTED_FORMATS.keys())
            if f.lower().lstrip(".") in SUPPORTED_FORMATS
        }
        if not enabled_formats:
            raise ValueError("No valid video/audio formats selected.")

        total_bytes = get_source_size(config.source_path)
        jid = job_id or uuid.uuid4().hex[:12]
        out_root = Path(config.output_dir).resolve()
        video_dir = out_root / "video"
        audio_dir = out_root / "audio"
        thumb_dir = out_root / ".thumbnails"
        video_dir.mkdir(parents=True, exist_ok=True)
        audio_dir.mkdir(parents=True, exist_ok=True)

        job = ScanJob(
            id=jid,
            kind="scan",
            source_path=os.path.abspath(config.source_path),
            output_path=str(out_root),
            status="running",
            total_bytes=total_bytes,
            started_at=_utc_now_iso(),
            formats=sorted(enabled_formats),
        )
        if self.catalog:
            self.catalog.upsert_job(job)

        recovered: list[RecoveredFile] = []
        seen_hashes: dict[str, str] = {}
        max_file_bytes = config.max_file_size_mb * 1024 * 1024
        chunk_bytes = max(1024 * 1024, config.chunk_size_mb * 1024 * 1024)
        start_time = time.monotonic()
        skip_until = 0
        file_seq = 0
        last_notify = 0.0

        try:
            with open(config.source_path, "rb") as fh:
                chunk_start = 0
                while chunk_start < total_bytes:
                    if cancel_event and cancel_event.is_set():
                        job.status = "cancelled"
                        break

                    if skip_until > chunk_start:
                        # Advance directly past already-carved file region
                        chunk_start = skip_until
                        if chunk_start >= total_bytes:
                            job.processed_bytes = total_bytes
                            job.current_offset = total_bytes
                            break

                    read_len = min(chunk_bytes + self.OVERLAP_BYTES, total_bytes - chunk_start)
                    fh.seek(chunk_start)
                    chunk = fh.read(read_len)
                    if not chunk:
                        break

                    # Process signatures inside [chunk_start, chunk_end)
                    effective_end = min(chunk_start + chunk_bytes, total_bytes)
                    for match in HEADER_REGEX.finditer(chunk):
                        if cancel_event and cancel_event.is_set():
                            job.status = "cancelled"
                            break
                        match_abs = chunk_start + match.start()
                        if match_abs >= effective_end:
                            break
                        if match_abs < skip_until:
                            continue

                        group = match.lastgroup
                        if not group:
                            continue
                        parser = PARSERS.get(group)
                        if not parser:
                            continue

                        # For `ftyp`, actual box start is 4 bytes earlier
                        candidate_start = match_abs - 4 if group == "ftyp" else match_abs
                        if candidate_start < skip_until:
                            continue
                        if config.sector_aligned_only and (candidate_start % config.sector_size != 0):
                            continue

                        # Fast format pre-filter before calling full parser
                        if group == "flac" and "flac" not in enabled_formats:
                            continue
                        if group == "flv" and "flv" not in enabled_formats:
                            continue
                        if group == "ogg" and "ogg" not in enabled_formats:
                            continue
                        if group in ("id3", "mp3_sync") and "mp3" not in enabled_formats:
                            continue
                        if group == "adts_sync" and "aac" not in enabled_formats:
                            continue

                        saved_pos = fh.tell()
                        candidate = parser(fh, match_abs, total_bytes, max_file_bytes)
                        fh.seek(saved_pos)

                        if candidate is None:
                            continue
                        if candidate.extension not in enabled_formats:
                            continue
                        if candidate.size < config.min_file_size_bytes:
                            continue

                        file_seq += 1
                        file_id = f"{jid}_{file_seq:04d}"
                        target_dir = video_dir if candidate.media_type == "video" else audio_dir
                        filename = f"{candidate.media_type}_{file_seq:04d}_0x{candidate.offset:08X}.{candidate.extension}"
                        dest_path = target_dir / filename

                        written, sha256 = _extract_slice_and_hash(
                            fh, candidate.offset, candidate.size, dest_path
                        )
                        if written < config.min_file_size_bytes:
                            dest_path.unlink(missing_ok=True)
                            continue

                        is_dup = False
                        dup_of = None
                        if config.deduplicate and sha256 in seen_hashes:
                            is_dup = True
                            dup_of = seen_hashes[sha256]
                        else:
                            seen_hashes[sha256] = file_id

                        if config.verify_media:
                            health, media_meta, thumb_path, waveform = inspect_media(
                                dest_path,
                                candidate.media_type,
                                thumbnail_dir=thumb_dir,
                                file_id=file_id,
                            )
                        else:
                            health = "unverified"
                            media_meta = MediaMetadata()
                            thumb_path = None
                            waveform = []

                        rf = RecoveredFile(
                            id=file_id,
                            job_id=jid,
                            filename=filename,
                            file_path=str(dest_path),
                            extension=candidate.extension,
                            mime_type=candidate.mime_type,
                            media_type=candidate.media_type,  # type: ignore[arg-type]
                            offset_bytes=candidate.offset,
                            size_bytes=written,
                            sha256=sha256,
                            confidence=candidate.confidence,
                            health=health,
                            is_duplicate=is_dup,
                            duplicate_of=dup_of,
                            recovery_notes=candidate.note,
                            thumbnail_path=thumb_path,
                            waveform_peaks=waveform,
                            metadata=media_meta,
                        )
                        recovered.append(rf)
                        job.recovered_count += 1
                        if health == "healthy":
                            job.healthy_count += 1
                        elif health == "partial":
                            job.partial_count += 1
                        elif health == "corrupted":
                            job.corrupted_count += 1
                        if is_dup:
                            job.duplicate_count += 1

                        # Skip past carved file to avoid double-extracting embedded tracks
                        skip_until = candidate.offset + written
                        if self.catalog:
                            self.catalog.insert_file(rf)
                            self.catalog.upsert_job(job)
                        if progress_cb:
                            elapsed = max(0.001, time.monotonic() - start_time)
                            job.current_offset = skip_until
                            job.processed_bytes = min(total_bytes, skip_until)
                            job.speed_mb_s = round((job.processed_bytes / (1024 * 1024)) / elapsed, 2)
                            progress_cb(job, rf)

                    chunk_start = max(effective_end, skip_until)
                    elapsed = max(0.001, time.monotonic() - start_time)
                    job.current_offset = min(total_bytes, chunk_start)
                    job.processed_bytes = job.current_offset
                    job.speed_mb_s = round((job.processed_bytes / (1024 * 1024)) / elapsed, 2)

                    now = time.monotonic()
                    if now - last_notify >= 0.15 or job.processed_bytes >= total_bytes:
                        last_notify = now
                        if self.catalog:
                            self.catalog.upsert_job(job)
                        if progress_cb:
                            progress_cb(job, None)

            if job.status == "running":
                job.status = "completed"
                job.processed_bytes = total_bytes
                job.current_offset = total_bytes
        except Exception as exc:
            job.status = "failed"
            job.error_message = str(exc)

        job.finished_at = _utc_now_iso()
        if self.catalog:
            self.catalog.upsert_job(job)
        export_manifest(job, recovered, out_root)
        if progress_cb:
            progress_cb(job, None)
        return job, recovered
