"""Safe read-only device discovery and ddrescue-style disk imaging."""

from __future__ import annotations

import json
import os
import platform
import shutil
import stat
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable

from mediasalvage.models import DeviceInfo


def get_source_size(path: str) -> int:
    """Return total byte length for regular files or Linux/macOS block devices."""
    p = Path(path)
    st = os.stat(p)
    if stat.S_ISREG(st.st_mode):
        return st.st_size
    if stat.S_ISBLK(st.st_mode):
        with open(p, "rb") as fh:
            fh.seek(0, os.SEEK_END)
            return fh.tell()
    raise ValueError(f"Source path is neither a regular file nor a block device: {path}")


def ensure_safe_output_path(source_path: str, output_path: str) -> None:
    """Prevent destructive writes targeting the source disk, partition, or image file."""
    src_real = os.path.realpath(source_path)
    dst_real = os.path.realpath(output_path)

    if src_real == dst_real:
        raise ValueError("Safety block: output path cannot be the same as the source path.")

    # Refuse writing into the source if source is a directory/mount
    if dst_real.startswith(src_real + os.sep):
        raise ValueError("Safety block: output path cannot be inside the source path.")

    # If the destination resolves onto a mounted partition that belongs to the source disk
    if src_real.startswith("/dev/"):
        devices = list_storage_devices()
        for dev in devices:
            if dev.mountpoint and (
                dst_real == dev.mountpoint or dst_real.startswith(dev.mountpoint.rstrip(os.sep) + os.sep)
            ):
                if src_real == dev.path or dev.path.startswith(src_real):
                    raise ValueError(
                        f"Safety block: output directory '{output_path}' is mounted on source device '{dev.path}'."
                    )


def _list_linux_devices() -> list[DeviceInfo]:
    if not shutil.which("lsblk"):
        return []
    try:
        proc = subprocess.run(
            ["lsblk", "-J", "-b", "-o", "NAME,PATH,SIZE,TYPE,RM,MODEL,FSTYPE,MOUNTPOINT,LABEL"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return []
        payload = json.loads(proc.stdout)
    except (OSError, ValueError, subprocess.SubprocessError):
        return []

    results: list[DeviceInfo] = []

    def _walk(nodes: list[dict]) -> None:
        for node in nodes:
            dtype = str(node.get("type") or "")
            if dtype in ("disk", "part", "loop"):
                rm = bool(node.get("rm"))
                model = str(node.get("model") or "").strip()
                mp = str(node.get("mountpoint") or "").strip()
                fstype = str(node.get("fstype") or "").strip()
                label = str(node.get("label") or "").strip()
                hint = (
                    "Removable media detected — create a read-only .img backup before carving."
                    if rm
                    else "Always target an unmounted partition or disk image copy."
                )
                results.append(
                    DeviceInfo(
                        path=str(node.get("path") or f"/dev/{node.get('name', '')}"),
                        name=str(node.get("name") or ""),
                        size_bytes=int(node.get("size") or 0),
                        device_type=dtype,
                        removable=rm,
                        model=model,
                        fstype=fstype,
                        mountpoint=mp,
                        label=label,
                        read_only_hint=hint,
                    )
                )
            children = node.get("children")
            if isinstance(children, list):
                _walk(children)

    _walk(payload.get("blockdevices", []))
    return results


def _list_macos_devices() -> list[DeviceInfo]:
    if not shutil.which("diskutil"):
        return []
    try:
        proc = subprocess.run(["diskutil", "list"], capture_output=True, text=True, timeout=10, check=False)
        if proc.returncode != 0:
            return []
    except (OSError, subprocess.SubprocessError):
        return []
    results: list[DeviceInfo] = []
    for line in proc.stdout.splitlines():
        if line.startswith("/dev/disk"):
            dev_path = line.split()[0]
            results.append(
                DeviceInfo(
                    path=dev_path,
                    name=os.path.basename(dev_path),
                    size_bytes=0,
                    device_type="disk",
                    removable="external" in line.lower(),
                    model="macOS Disk (use diskutil info for details)",
                )
            )
    return results


def list_storage_devices() -> list[DeviceInfo]:
    """Detect attached drives, partitions, and removable memory cards across platforms."""
    system = platform.system().lower()
    if system == "linux":
        return _list_linux_devices()
    if system == "darwin":
        return _list_macos_devices()
    return []


def create_disk_image(
    source_path: str,
    output_image_path: str,
    *,
    chunk_size: int = 1024 * 1024,
    sector_size: int = 512,
    progress_cb: Callable[[int, int, int, float], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict:
    """Create a read-only forensic image (.img) with bad-sector recovery and .map.json log.

    On read errors (corrupted hard disk / failing SD card), falls back to sector-by-sector
    reads and zero-fills unreadable sectors while recording exact bad-sector ranges.
    """
    ensure_safe_output_path(source_path, output_image_path)
    total_bytes = get_source_size(source_path)

    out_path = Path(output_image_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    map_path = out_path.with_suffix(out_path.suffix + ".map.json")

    bad_ranges: list[dict[str, int]] = []
    bad_sector_count = 0
    processed = 0
    start_time = time.monotonic()

    with open(source_path, "rb") as src, open(out_path, "wb") as dst:
        while processed < total_bytes:
            if cancel_event and cancel_event.is_set():
                break
            to_read = min(chunk_size, total_bytes - processed)
            try:
                src.seek(processed)
                data = src.read(to_read)
                if not data:
                    # Unexpected early EOF — zero-fill remaining sector range and stop
                    break
                dst.write(data)
                processed += len(data)
            except OSError:
                # Bad sector encountered in this chunk — drop to sector-by-sector reads
                chunk_end = processed + to_read
                while processed < chunk_end:
                    if cancel_event and cancel_event.is_set():
                        break
                    sec_len = min(sector_size, chunk_end - processed)
                    try:
                        src.seek(processed)
                        sec_data = src.read(sec_len)
                        if not sec_data:
                            sec_data = b"\x00" * sec_len
                            bad_sector_count += 1
                            _append_bad_range(bad_ranges, processed, sec_len)
                    except OSError:
                        sec_data = b"\x00" * sec_len
                        bad_sector_count += 1
                        _append_bad_range(bad_ranges, processed, sec_len)
                    dst.write(sec_data)
                    processed += len(sec_data)

            if progress_cb:
                elapsed = max(0.001, time.monotonic() - start_time)
                speed_mb_s = (processed / (1024 * 1024)) / elapsed
                progress_cb(processed, total_bytes, bad_sector_count, speed_mb_s)

        dst.flush()

    report = {
        "source_path": os.path.abspath(source_path),
        "output_image_path": str(out_path.resolve()),
        "total_bytes": total_bytes,
        "imaged_bytes": processed,
        "sector_size": sector_size,
        "bad_sectors": bad_sector_count,
        "bad_ranges": bad_ranges,
        "cancelled": bool(cancel_event and cancel_event.is_set()),
        "elapsed_sec": round(time.monotonic() - start_time, 3),
    }
    map_path.write_text(json.dumps(report, indent=2), encoding="utf-8")
    report["map_path"] = str(map_path.resolve())
    return report


def _append_bad_range(ranges: list[dict[str, int]], offset: int, length: int) -> None:
    if ranges and ranges[-1]["offset"] + ranges[-1]["length"] == offset:
        ranges[-1]["length"] += length
    else:
        ranges.append({"offset": offset, "length": length})
