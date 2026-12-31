"""End-to-end tests for demo generation, disk imaging safety, and carving engine."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from mediasalvage.demo import generate_demo_image
from mediasalvage.devices import create_disk_image, ensure_safe_output_path
from mediasalvage.engine import CarvingEngine, RecoveryCatalog
from mediasalvage.models import ScanConfig


def test_safety_blocks_same_source_and_output(tmp_path: Path):
    img = tmp_path / "card.img"
    img.write_bytes(b"\x00" * 4096)
    with pytest.raises(ValueError, match="Safety block"):
        ensure_safe_output_path(str(img), str(img))


def test_demo_image_scan_and_deduplication(tmp_path: Path):
    from mediasalvage.validator import HAS_PYAV

    img_path = tmp_path / "sample_sd.img"
    demo_info = generate_demo_image(img_path)
    assert demo_info["embedded_count"] >= (4 if HAS_PYAV else 2)

    out_dir = tmp_path / "recovered"
    catalog = RecoveryCatalog(out_dir / "catalog.sqlite")
    engine = CarvingEngine(catalog=catalog)

    # Use a small chunk size to also verify cross-chunk boundary safety
    cfg = ScanConfig(
        source_path=str(img_path),
        output_dir=str(out_dir),
        chunk_size_mb=1,
        min_file_size_bytes=1024,
        deduplicate=True,
        verify_media=True,
    )
    job, files = engine.scan(cfg)
    assert job.status == "completed"
    assert len(files) >= demo_info["embedded_count"] - 1

    # Verify manifest files written
    manifest_json = out_dir / "manifest.json"
    manifest_csv = out_dir / "manifest.csv"
    assert manifest_json.exists()
    assert manifest_csv.exists()

    parsed = json.loads(manifest_json.read_text(encoding="utf-8"))
    assert parsed["job"]["recovered_count"] == len(files)

    # Verify WAV duplicate was detected via SHA-256
    wavs = [f for f in files if f.extension == "wav"]
    assert len(wavs) == 2
    assert any(f.is_duplicate for f in wavs)

    # Verify at least one video and one audio file decoded as healthy when PyAV is installed
    if HAS_PYAV:
        assert any(f.media_type == "video" and f.health == "healthy" for f in files)
        assert any(f.media_type == "audio" and f.health == "healthy" for f in files)


def test_create_disk_image_roundtrip(tmp_path: Path):
    src = tmp_path / "src.bin"
    payload = b"SECTOR_DATA" * 1024
    src.write_bytes(payload)
    dst = tmp_path / "backup.img"
    report = create_disk_image(str(src), str(dst), chunk_size=4096)
    assert dst.read_bytes() == payload
    assert report["bad_sectors"] == 0
    assert Path(report["map_path"]).exists()
