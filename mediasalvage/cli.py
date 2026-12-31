"""Command-line interface for MediaSalvage."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from mediasalvage.demo import generate_demo_image
from mediasalvage.devices import create_disk_image, list_storage_devices
from mediasalvage.engine import CarvingEngine, RecoveryCatalog
from mediasalvage.models import ScanConfig
from mediasalvage.signatures import SUPPORTED_FORMATS
from mediasalvage.validator import inspect_media


def _fmt_bytes(num: int) -> str:
    value = float(num)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0:
            return f"{value:.1f} {unit}"
        value /= 1024.0
    return f"{value:.1f} PB"


def _cmd_devices(_args: argparse.Namespace) -> int:
    devices = list_storage_devices()
    if not devices:
        print("No physical storage devices reported (or lsblk/diskutil unavailable).")
        print("You can still scan any raw disk image (.img, .dd, .raw, .bin) or folder dump.")
        return 0
    print(f"{'PATH':<18} {'TYPE':<6} {'RM':<4} {'SIZE':<11} {'FS':<8} {'MOUNT / MODEL'}")
    print("-" * 80)
    for d in devices:
        rm = "yes" if d.removable else "no"
        tail = " | ".join(x for x in (d.mountpoint, d.label, d.model) if x)
        print(f"{d.path:<18} {d.device_type:<6} {rm:<4} {_fmt_bytes(d.size_bytes):<11} {d.fstype:<8} {tail}")
    print("\nTip: Always create a read-only image with `mediasalvage image <dev> backup.img` before scanning.")
    return 0


def _cmd_image(args: argparse.Namespace) -> int:
    def _on_progress(done: int, total: int, bad: int, speed: float) -> None:
        pct = (done / total * 100.0) if total else 0.0
        sys.stdout.write(
            f"\rImaging: {pct:6.2f}%  ({_fmt_bytes(done)} / {_fmt_bytes(total)})  "
            f"{speed:.1f} MB/s  bad sectors: {bad}"
        )
        sys.stdout.flush()

    print(f"Creating read-only image: {args.source} -> {args.output}")
    report = create_disk_image(
        args.source,
        args.output,
        chunk_size=args.chunk_mb * 1024 * 1024,
        sector_size=args.sector_size,
        progress_cb=_on_progress,
    )
    print()
    print(f"Done. Imaged {_fmt_bytes(report['imaged_bytes'])} with {report['bad_sectors']} bad sectors.")
    print(f"Bad-sector map saved to: {report['map_path']}")
    return 0


def _cmd_scan(args: argparse.Namespace) -> int:
    out_dir = Path(args.out).resolve()
    catalog = RecoveryCatalog(out_dir / "catalog.sqlite")
    engine = CarvingEngine(catalog=catalog)
    formats = [f.strip().lower() for f in args.formats.split(",") if f.strip()] if args.formats else []

    cfg = ScanConfig(
        source_path=args.source,
        output_dir=str(out_dir),
        formats=formats,
        max_file_size_mb=args.max_size_mb,
        min_file_size_bytes=args.min_size_kb * 1024,
        deduplicate=not args.no_dedup,
        verify_media=not args.no_verify,
        sector_aligned_only=args.sector_aligned,
        sector_size=args.sector_size,
    )

    def _on_progress(job, rf) -> None:
        if rf is not None:
            sys.stdout.write(
                f"\n[+] Found {rf.filename} ({_fmt_bytes(rf.size_bytes)}, "
                f"health={rf.health}, offset=0x{rf.offset_bytes:08X}"
                f"{', DUPLICATE' if rf.is_duplicate else ''})"
            )
        sys.stdout.write(
            f"\rScanning: {job.progress_pct:6.2f}%  "
            f"({_fmt_bytes(job.processed_bytes)} / {_fmt_bytes(job.total_bytes)})  "
            f"found={job.recovered_count}  {job.speed_mb_s:.1f} MB/s"
        )
        sys.stdout.flush()

    print(f"Scanning {args.source} (read-only) -> {out_dir}")
    job, files = engine.scan(cfg, progress_cb=_on_progress)
    print("\n")
    print(f"Status:    {job.status}")
    print(f"Recovered: {job.recovered_count} files "
          f"(healthy={job.healthy_count}, partial={job.partial_count}, "
          f"corrupted={job.corrupted_count}, duplicates={job.duplicate_count})")
    print(f"Manifest:  {out_dir / 'manifest.json'}")
    print(f"CSV:       {out_dir / 'manifest.csv'}")
    if job.status == "failed":
        print(f"Error:     {job.error_message}", file=sys.stderr)
        return 1
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    target = Path(args.path)
    if not target.exists():
        print(f"Path not found: {target}", file=sys.stderr)
        return 1
    files = [target] if target.is_file() else sorted(p for p in target.rglob("*") if p.is_file())
    media_exts = set(SUPPORTED_FORMATS.keys())
    checked = 0
    for f in files:
        ext = f.suffix.lower().lstrip(".")
        if ext not in media_exts:
            continue
        mtype = SUPPORTED_FORMATS[ext].media_type
        health, meta, _t, _w = inspect_media(f, mtype)
        detail = f"{meta.duration_sec}s" if meta.duration_sec else "n/a"
        codec = meta.video_codec or meta.audio_codec or "-"
        print(f"[{health.upper():<10}] {f.name:<38} codec={codec:<10} dur={detail}")
        checked += 1
    print(f"Verified {checked} media file(s).")
    return 0


def _cmd_demo(args: argparse.Namespace) -> int:
    info = generate_demo_image(args.output)
    print(f"Created sample corrupted SD card image: {info['image_path']} ({_fmt_bytes(info['size_bytes'])})")
    print(f"Embedded {info['embedded_count']} real media files:")
    for item in info["embedded"]:
        print(f"  - 0x{item['offset']:08X}  {item['format'].upper():<4}  {_fmt_bytes(item['size']):<10}  {item['label']}")
    return 0


def _cmd_web(args: argparse.Namespace) -> int:
    import uvicorn

    from mediasalvage.web.app import create_app

    workspace = Path(args.workspace).resolve()
    workspace.mkdir(parents=True, exist_ok=True)
    os.environ["MEDIASALVAGE_WORKSPACE"] = str(workspace)
    app = create_app(workspace)
    print(f"Starting MediaSalvage Web UI at http://{args.host}:{args.port}")
    print(f"Workspace directory: {workspace}")
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mediasalvage",
        description="Read-only video & audio data recovery for corrupted drives, formatted SD cards, and deleted files.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_dev = sub.add_parser("devices", help="List attached disks, partitions, and removable memory cards.")
    p_dev.set_defaults(func=_cmd_devices)

    p_img = sub.add_parser("image", help="Create a safe read-only disk image with bad-sector logging.")
    p_img.add_argument("source", help="Source device path (e.g. /dev/sdb) or file")
    p_img.add_argument("output", help="Destination image path (e.g. card_backup.img)")
    p_img.add_argument("--chunk-mb", type=int, default=1, help="Read chunk size in MiB (default: 1)")
    p_img.add_argument("--sector-size", type=int, default=512, help="Fallback sector size in bytes (default: 512)")
    p_img.set_defaults(func=_cmd_image)

    p_scan = sub.add_parser("scan", help="Carve video and audio files from a disk image or device.")
    p_scan.add_argument("source", help="Source disk image (.img, .dd, .raw) or block device")
    p_scan.add_argument("--out", "-o", required=True, help="Output directory for recovered files and manifests")
    p_scan.add_argument(
        "--formats",
        default="",
        help=f"Comma-separated formats (default: all: {','.join(sorted(SUPPORTED_FORMATS))})",
    )
    p_scan.add_argument("--max-size-mb", type=int, default=4096, help="Max carved file size in MiB (default: 4096)")
    p_scan.add_argument("--min-size-kb", type=int, default=4, help="Min carved file size in KiB (default: 4)")
    p_scan.add_argument("--no-dedup", action="store_true", help="Disable SHA-256 duplicate tagging")
    p_scan.add_argument("--no-verify", action="store_true", help="Skip PyAV playability inspection")
    p_scan.add_argument("--sector-aligned", action="store_true", help="Only match headers aligned to sector size")
    p_scan.add_argument("--sector-size", type=int, default=512, help="Sector size in bytes (default: 512)")
    p_scan.set_defaults(func=_cmd_scan)

    p_ver = sub.add_parser("verify", help="Verify playability and codecs of recovered media files.")
    p_ver.add_argument("path", help="Recovered file or directory to inspect")
    p_ver.set_defaults(func=_cmd_verify)

    p_demo = sub.add_parser("demo", help="Generate a simulated corrupted SD card image with real video & audio.")
    p_demo.add_argument("output", nargs="?", default="sample_sd_card.img", help="Output .img file path")
    p_demo.set_defaults(func=_cmd_demo)

    p_web = sub.add_parser("web", help="Launch the MediaSalvage browser-based recovery workstation.")
    p_web.add_argument("--host", default="127.0.0.1", help="Bind address (default: 127.0.0.1)")
    p_web.add_argument("--port", type=int, default=8080, help="Port number (default: 8080)")
    p_web.add_argument("--workspace", default="./mediasalvage_workspace", help="Directory for catalog, images, and recoveries")
    p_web.set_defaults(func=_cmd_web)

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return int(args.func(args))
