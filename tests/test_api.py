"""Tests for the FastAPI backend endpoints."""

from __future__ import annotations

import time
from pathlib import Path

from fastapi.testclient import TestClient

from mediasalvage.web.app import create_app


def test_web_api_end_to_end(tmp_path: Path):
    app = create_app(workspace_dir=tmp_path / "ws")
    client = TestClient(app)

    # Info endpoint
    r = client.get("/api/info")
    assert r.status_code == 200
    assert len(r.json()["formats"]) >= 10

    # Index serves Web UI HTML
    home = client.get("/")
    assert home.status_code == 200
    assert "MediaSalvage" in home.text

    # Generate demo SD card
    demo_resp = client.post("/api/demo")
    assert demo_resp.status_code == 200
    demo_path = demo_resp.json()["image_path"]

    # Launch scan job
    scan_resp = client.post("/api/jobs/scan", json={"source_path": demo_path})
    assert scan_resp.status_code == 200
    job_id = scan_resp.json()["id"]

    # Wait for background worker to finish
    for _ in range(100):
        jr = client.get(f"/api/jobs/{job_id}")
        assert jr.status_code == 200
        if jr.json()["status"] in ("completed", "failed"):
            break
        time.sleep(0.1)

    final_job = client.get(f"/api/jobs/{job_id}").json()
    assert final_job["status"] == "completed"
    assert final_job["recovered_count"] >= 3

    # List recovered files
    files_resp = client.get(f"/api/files?job_id={job_id}")
    assert files_resp.status_code == 200
    files = files_resp.json()["files"]
    assert len(files) == final_job["recovered_count"]

    first_id = files[0]["id"]
    hex_resp = client.get(f"/api/files/{first_id}/hex?length=64")
    assert hex_resp.status_code == 200
    assert len(hex_resp.json()["rows"]) == 4

    # Manifest CSV
    csv_resp = client.get(f"/api/jobs/{job_id}/manifest/csv")
    assert csv_resp.status_code == 200
    assert "sha256" in csv_resp.text

    # ZIP export
    zip_resp = client.post("/api/files/export-zip", json={"file_ids": [first_id]})
    assert zip_resp.status_code == 200
    assert zip_resp.headers["content-type"] == "application/zip"
