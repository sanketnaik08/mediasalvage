"""FastAPI backend powering the MediaSalvage web recovery workstation."""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import threading
import time
import uuid
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, HTTPException, Query, UploadFile
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from mediasalvage import __version__
from mediasalvage.demo import generate_demo_image
from mediasalvage.devices import create_disk_image, ensure_safe_output_path, get_source_size, list_storage_devices
from mediasalvage.engine import CarvingEngine, RecoveryCatalog
from mediasalvage.models import RecoveredFile, ScanConfig, ScanJob
from mediasalvage.signatures import SUPPORTED_FORMATS
from mediasalvage.validator import HAS_PYAV

STATIC_DIR = Path(__file__).parent / "static"


class ScanRequest(BaseModel):
    source_path: str
    output_dir: str | None = None
    formats: list[str] = Field(default_factory=list)
    max_file_size_mb: int = Field(default=4096, ge=1, le=65536)
    min_file_size_bytes: int = Field(default=4096, ge=512, le=104857600)
    deduplicate: bool = True
    verify_media: bool = True
    sector_aligned_only: bool = False
    sector_size: int = Field(default=512, ge=512, le=65536)


class ImageRequest(BaseModel):
    source_path: str
    output_image_path: str | None = None
    chunk_size_mb: int = Field(default=1, ge=1, le=64)
    sector_size: int = Field(default=512, ge=512, le=65536)


class ExportZipRequest(BaseModel):
    file_ids: list[str]


def _sanitize_filename(name: str) -> str:
    base = Path(name).name
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", base).strip("._")
    return cleaned or "disk_image.img"


def _format_hex_dump(path: Path, length: int = 256) -> list[dict[str, str]]:
    with open(path, "rb") as fh:
        data = fh.read(length)
    rows: list[dict[str, str]] = []
    for i in range(0, len(data), 16):
        chunk = data[i : i + 16]
        hex_part = " ".join(f"{b:02X}" for b in chunk)
        ascii_part = "".join(chr(b) if 32 <= b <= 126 else "." for b in chunk)
        rows.append(
            {
                "offset": f"0x{i:04X}",
                "hex": hex_part,
                "ascii": ascii_part,
            }
        )
    return rows


def create_app(workspace_dir: str | Path | None = None) -> FastAPI:
    ws_path = Path(
        workspace_dir or os.environ.get("MEDIASALVAGE_WORKSPACE") or "./mediasalvage_workspace"
    ).resolve()
    ws_path.mkdir(parents=True, exist_ok=True)
    images_dir = ws_path / "images"
    recoveries_dir = ws_path / "recoveries"
    images_dir.mkdir(parents=True, exist_ok=True)
    recoveries_dir.mkdir(parents=True, exist_ok=True)

    catalog = RecoveryCatalog(ws_path / "catalog.sqlite")
    engine = CarvingEngine(catalog=catalog)

    cancel_events: dict[str, threading.Event] = {}
    job_queues: dict[str, list[dict[str, Any]]] = {}
    job_lock = threading.Lock()

    def _push_event(job_id: str, event_type: str, payload: dict[str, Any]) -> None:
        with job_lock:
            buf = job_queues.setdefault(job_id, [])
            buf.append({"type": event_type, "data": payload})
            if len(buf) > 500:
                del buf[: len(buf) - 500]

    app = FastAPI(title="MediaSalvage API", version=__version__)
    app.state.workspace = ws_path
    app.state.catalog = catalog

    # ------------------------------------------------------------------
    # Info & devices
    # ------------------------------------------------------------------

    @app.get("/api/info")
    def get_info() -> dict[str, Any]:
        return {
            "version": __version__,
            "pyav_available": HAS_PYAV,
            "workspace_dir": str(ws_path),
            "images_dir": str(images_dir),
            "recoveries_dir": str(recoveries_dir),
            "formats": [
                {
                    "extension": spec.extension,
                    "media_type": spec.media_type,
                    "mime_type": spec.mime_type,
                    "description": spec.description,
                }
                for spec in SUPPORTED_FORMATS.values()
            ],
        }

    @app.get("/api/devices")
    def get_devices() -> dict[str, Any]:
        devices = [d.to_dict() for d in list_storage_devices()]
        # Also include existing disk images inside workspace/images for convenience
        workspace_images = []
        for p in sorted(images_dir.iterdir(), key=lambda x: x.stat().st_mtime, reverse=True):
            if p.is_file() and not p.name.endswith(".map.json"):
                workspace_images.append(
                    {
                        "name": p.name,
                        "path": str(p.resolve()),
                        "size_bytes": p.stat().st_size,
                    }
                )
        return {"devices": devices, "workspace_images": workspace_images}

    @app.post("/api/demo")
    def create_demo() -> dict[str, Any]:
        demo_path = images_dir / "sample_formatted_sd_card.img"
        info = generate_demo_image(demo_path)
        return info

    @app.post("/api/upload")
    async def upload_image(file: UploadFile = File(...)) -> dict[str, Any]:
        safe_name = _sanitize_filename(file.filename or "uploaded_card.img")
        dest = images_dir / f"{uuid.uuid4().hex[:6]}_{safe_name}"
        size = 0
        try:
            with open(dest, "wb") as out:
                while True:
                    chunk = await file.read(1024 * 1024)
                    if not chunk:
                        break
                    out.write(chunk)
                    size += len(chunk)
        finally:
            await file.close()
        return {
            "name": dest.name,
            "path": str(dest.resolve()),
            "size_bytes": size,
        }

    # ------------------------------------------------------------------
    # Jobs (scan & imaging)
    # ------------------------------------------------------------------

    @app.post("/api/jobs/scan")
    def start_scan(req: ScanRequest) -> dict[str, Any]:
        src = req.source_path.strip()
        if not src or not os.path.exists(src):
            raise HTTPException(status_code=400, detail=f"Source path not found: {src}")

        job_id = uuid.uuid4().hex[:12]
        out_dir = Path(req.output_dir.strip()).resolve() if req.output_dir else (recoveries_dir / f"scan_{job_id}")
        try:
            ensure_safe_output_path(src, str(out_dir))
            total = get_source_size(src)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        cancel_evt = threading.Event()
        cancel_events[job_id] = cancel_evt
        cfg = ScanConfig(
            source_path=src,
            output_dir=str(out_dir),
            formats=req.formats,
            max_file_size_mb=req.max_file_size_mb,
            min_file_size_bytes=req.min_file_size_bytes,
            deduplicate=req.deduplicate,
            verify_media=req.verify_media,
            sector_aligned_only=req.sector_aligned_only,
            sector_size=req.sector_size,
        )

        # Register pending job immediately so UI can subscribe right away
        pending_job = ScanJob(
            id=job_id,
            kind="scan",
            source_path=os.path.abspath(src),
            output_path=str(out_dir),
            status="running",
            total_bytes=total,
            started_at=datetime.now(timezone.utc).isoformat(),
            formats=req.formats,
        )
        catalog.upsert_job(pending_job)

        def _worker() -> None:
            def _on_progress(job: ScanJob, rf: RecoveredFile | None) -> None:
                if rf is not None:
                    _push_event(job_id, "file", rf.to_dict())
                _push_event(job_id, "progress", job.to_dict())

            try:
                job, _files = engine.scan(cfg, job_id=job_id, progress_cb=_on_progress, cancel_event=cancel_evt)
                _push_event(job_id, "done", job.to_dict())
            except Exception as exc:
                pending_job.status = "failed"
                pending_job.error_message = str(exc)
                pending_job.finished_at = datetime.now(timezone.utc).isoformat()
                catalog.upsert_job(pending_job)
                _push_event(job_id, "done", pending_job.to_dict())
            finally:
                cancel_events.pop(job_id, None)

        threading.Thread(target=_worker, daemon=True, name=f"scan-{job_id}").start()
        return pending_job.to_dict()

    @app.post("/api/jobs/image")
    def start_image(req: ImageRequest) -> dict[str, Any]:
        src = req.source_path.strip()
        if not src or not os.path.exists(src):
            raise HTTPException(status_code=400, detail=f"Source path not found: {src}")

        job_id = uuid.uuid4().hex[:12]
        out_img = (
            Path(req.output_image_path.strip()).resolve()
            if req.output_image_path
            else (images_dir / f"backup_{job_id}.img")
        )
        try:
            ensure_safe_output_path(src, str(out_img))
            total = get_source_size(src)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        cancel_evt = threading.Event()
        cancel_events[job_id] = cancel_evt
        job = ScanJob(
            id=job_id,
            kind="image",
            source_path=os.path.abspath(src),
            output_path=str(out_img),
            status="running",
            total_bytes=total,
            started_at=datetime.now(timezone.utc).isoformat(),
        )
        catalog.upsert_job(job)

        def _worker() -> None:
            last_push = 0.0

            def _on_progress(done: int, tot: int, bad: int, speed: float) -> None:
                nonlocal last_push
                job.processed_bytes = done
                job.total_bytes = tot
                job.current_offset = done
                job.bad_sectors = bad
                job.speed_mb_s = round(speed, 2)
                now = time.monotonic()
                if now - last_push >= 0.15 or done >= tot:
                    last_push = now
                    catalog.upsert_job(job)
                    _push_event(job_id, "progress", job.to_dict())

            try:
                report = create_disk_image(
                    src,
                    str(out_img),
                    chunk_size=req.chunk_size_mb * 1024 * 1024,
                    sector_size=req.sector_size,
                    progress_cb=_on_progress,
                    cancel_event=cancel_evt,
                )
                job.status = "cancelled" if report.get("cancelled") else "completed"
                job.processed_bytes = report["imaged_bytes"]
                job.bad_sectors = report["bad_sectors"]
            except Exception as exc:
                job.status = "failed"
                job.error_message = str(exc)
            finally:
                job.finished_at = datetime.now(timezone.utc).isoformat()
                catalog.upsert_job(job)
                _push_event(job_id, "done", job.to_dict())
                cancel_events.pop(job_id, None)

        threading.Thread(target=_worker, daemon=True, name=f"image-{job_id}").start()
        return job.to_dict()

    @app.post("/api/jobs/{job_id}/cancel")
    def cancel_job(job_id: str) -> dict[str, Any]:
        evt = cancel_events.get(job_id)
        if evt:
            evt.set()
            return {"status": "cancelling", "job_id": job_id}
        job = catalog.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        return {"status": job.status, "job_id": job_id}

    @app.get("/api/jobs")
    def list_jobs() -> dict[str, Any]:
        return {"jobs": [j.to_dict() for j in catalog.list_jobs()]}

    @app.get("/api/jobs/{job_id}")
    def get_job(job_id: str) -> dict[str, Any]:
        job = catalog.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        return job.to_dict()

    @app.get("/api/jobs/{job_id}/events")
    async def job_events(job_id: str) -> StreamingResponse:
        async def _stream():
            cursor = 0
            idle_ticks = 0
            while True:
                batch: list[dict[str, Any]] = []
                with job_lock:
                    q = job_queues.get(job_id, [])
                    if cursor < len(q):
                        batch = q[cursor:]
                        cursor = len(q)

                for evt in batch:
                    yield f"event: {evt['type']}\ndata: {json.dumps(evt['data'])}\n\n"
                    if evt["type"] == "done":
                        return

                if not batch:
                    idle_ticks += 1
                    job = catalog.get_job(job_id)
                    if job and job.status in ("completed", "cancelled", "failed"):
                        yield f"event: done\ndata: {json.dumps(job.to_dict())}\n\n"
                        return
                    if idle_ticks % 10 == 0:
                        yield ": keepalive\n\n"
                else:
                    idle_ticks = 0
                await asyncio.sleep(0.18)

        return StreamingResponse(
            _stream(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    @app.get("/api/jobs/{job_id}/manifest/{fmt}")
    def download_manifest(job_id: str, fmt: str) -> FileResponse:
        if fmt not in ("json", "csv"):
            raise HTTPException(status_code=400, detail="Manifest format must be json or csv")
        job = catalog.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="Job not found")
        mpath = Path(job.output_path) / f"manifest.{fmt}"
        if not mpath.exists():
            raise HTTPException(status_code=404, detail="Manifest not generated yet")
        media = "application/json" if fmt == "json" else "text/csv"
        return FileResponse(str(mpath), media_type=media, filename=f"mediasalvage_{job_id}.{fmt}")

    # ------------------------------------------------------------------
    # Recovered files
    # ------------------------------------------------------------------

    @app.get("/api/files")
    def list_files(
        job_id: str | None = Query(default=None),
        media_type: str | None = Query(default=None),
        health: str | None = Query(default=None),
        extension: str | None = Query(default=None),
        hide_duplicates: bool = Query(default=False),
        q: str | None = Query(default=None),
    ) -> dict[str, Any]:
        files = catalog.list_files(
            job_id=job_id,
            media_type=media_type,
            health=health,
            extension=extension,
            hide_duplicates=hide_duplicates,
        )
        if q:
            needle = q.strip().lower()
            files = [
                f
                for f in files
                if needle in f.filename.lower()
                or needle in f.extension.lower()
                or needle in f.metadata.video_codec.lower()
                or needle in f.metadata.audio_codec.lower()
                or needle in f"0x{f.offset_bytes:010x}"
                or needle in f.sha256.lower()
                or needle in f.recovery_notes.lower()
            ]
        return {"files": [f.to_dict() for f in files]}

    @app.get("/api/files/{file_id}")
    def get_file(file_id: str) -> dict[str, Any]:
        rf = catalog.get_file(file_id)
        if not rf:
            raise HTTPException(status_code=404, detail="Recovered file not found")
        return rf.to_dict()

    @app.get("/api/files/{file_id}/stream")
    def stream_file(file_id: str) -> FileResponse:
        rf = catalog.get_file(file_id)
        if not rf or not Path(rf.file_path).exists():
            raise HTTPException(status_code=404, detail="Recovered file not found on disk")
        return FileResponse(rf.file_path, media_type=rf.mime_type)

    @app.get("/api/files/{file_id}/download")
    def download_file(file_id: str) -> FileResponse:
        rf = catalog.get_file(file_id)
        if not rf or not Path(rf.file_path).exists():
            raise HTTPException(status_code=404, detail="Recovered file not found on disk")
        return FileResponse(rf.file_path, media_type=rf.mime_type, filename=rf.filename)

    @app.get("/api/files/{file_id}/thumbnail")
    def file_thumbnail(file_id: str) -> FileResponse:
        rf = catalog.get_file(file_id)
        if not rf or not rf.thumbnail_path or not Path(rf.thumbnail_path).exists():
            raise HTTPException(status_code=404, detail="No thumbnail available")
        return FileResponse(rf.thumbnail_path, media_type="image/jpeg")

    @app.get("/api/files/{file_id}/hex")
    def file_hex_peek(file_id: str, length: int = Query(default=256, ge=16, le=2048)) -> JSONResponse:
        rf = catalog.get_file(file_id)
        if not rf or not Path(rf.file_path).exists():
            raise HTTPException(status_code=404, detail="Recovered file not found on disk")
        rows = _format_hex_dump(Path(rf.file_path), length=length)
        return JSONResponse({"offset_start": rf.offset_bytes, "length": length, "rows": rows})

    @app.post("/api/files/export-zip")
    def export_zip(req: ExportZipRequest) -> StreamingResponse:
        if not req.file_ids:
            raise HTTPException(status_code=400, detail="No files selected for export")
        buf = io.BytesIO()
        manifest_rows = []
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_STORED) as zf:
            for fid in req.file_ids:
                rf = catalog.get_file(fid)
                if rf and Path(rf.file_path).exists():
                    arcname = f"{rf.media_type}/{rf.filename}"
                    zf.write(rf.file_path, arcname=arcname)
                    manifest_rows.append(rf.to_dict())
            zf.writestr("manifest.json", json.dumps(manifest_rows, indent=2))
        buf.seek(0)
        return StreamingResponse(
            buf,
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="mediasalvage_recovered.zip"'},
        )

    # Serve static SPA frontend
    if STATIC_DIR.exists():
        app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

        @app.get("/")
        def index() -> FileResponse:
            return FileResponse(str(STATIC_DIR / "index.html"))

    return app
