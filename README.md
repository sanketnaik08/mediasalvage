# MediaSalvage

Read-only, structure-aware **video & audio data recovery** application built in Python for corrupted hard disks, formatted memory cards (SD/microSD/USB), and deleted media files. Includes both a full **CLI** and a **FastAPI local Web UI**.

## Safety First

- Source drives and disk images are **always opened strictly read-only** (`"rb"`).
- Safety checks block writing recovered files or backup images onto the source device or mountpoint.
- For failing drives or corrupted SD cards, **create a backup image first** with `mediasalvage image`. Unreadable sectors are retried individually, zero-filled when dead, and logged into a `.map.json` file.

## Supported Video & Audio Formats

Unlike naive fixed-size carvers, MediaSalvage walks container structures (atoms, chunks, pages, tags, and audio frames) directly on disk with minimal memory overhead:

- **Video**: `MP4`, `MOV`, `3GP` (ISOBMFF box walker), `AVI` (RIFF chunk parser), `MKV`, `WebM` (EBML Segment parser), `FLV` (tag walker)
- **Audio**: `M4A` (ISOBMFF), `WAV` (RIFF), `MP3` (ID3v2 + consecutive MPEG Layer III frame walker), `FLAC` (metadata blocks + stream bounding), `OGG` (BOS-to-EOS page serial tracking), `AAC` (consecutive ADTS frame walker)

## Quick Start

Install in editable mode:

```bash
cd /home/antigravity/mediasalvage
pip install -e .
```

### 1. Launch the Web UI

```bash
python3 -m mediasalvage web --port 8080
```

Open `http://127.0.0.1:8080` in your browser. You can upload a disk image, pick a detected device/image, or click **Sample SD Card** to generate and scan a simulated formatted memory card containing real playable video and audio files.

### 2. CLI Commands

```bash
# List detected physical drives and removable memory cards
python3 -m mediasalvage devices

# Create a safe read-only disk image (with bad-sector retry & .map.json log)
python3 -m mediasalvage image /dev/sdb ./card_backup.img

# Generate a simulated corrupted/formatted SD card image with real video & audio
python3 -m mediasalvage demo ./sample_sd_card.img

# Carve video & audio files, verify playability with PyAV, deduplicate by SHA-256
python3 -m mediasalvage scan ./sample_sd_card.img --out ./recovered

# Filter to specific formats and sector-aligned headers
python3 -m mediasalvage scan ./card_backup.img --out ./recovered --formats mp4,mov,wav,mp3 --sector-aligned

# Re-verify playability of any recovered folder
python3 -m mediasalvage verify ./recovered
```

## Outputs

Each scan writes:
- `recovered/video/` and `recovered/audio/` — carved media files named with type, sequence, and hex disk offset
- `recovered/manifest.json` & `recovered/manifest.csv` — forensic catalog with byte offsets, SHA-256 digests, codecs, durations, health status (`healthy`, `partial`, `corrupted`), and duplicate flags
- `catalog.sqlite` — persistent database shared by the CLI and Web UI

## Running Tests

```bash
pytest -v
```
