"""Video & audio binary signatures and structure-aware container parsers.

Every parser operates directly on a seekable read-only binary stream so multi-GB
disk images and large video files can be carved with minimal RAM usage.
"""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass
from typing import BinaryIO, Callable

# ---------------------------------------------------------------------------
# Data structures
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class CarveCandidate:
    """Result of probing a potential media file header at a disk offset."""

    offset: int
    size: int
    extension: str
    media_type: str  # "video" | "audio"
    mime_type: str
    confidence: float  # 0.0 - 1.0
    note: str


@dataclass(frozen=True)
class FormatSpec:
    """Metadata describing a supported carved media format."""

    extension: str
    media_type: str  # "video" | "audio"
    mime_type: str
    description: str


SUPPORTED_FORMATS: dict[str, FormatSpec] = {
    "mp4": FormatSpec("mp4", "video", "video/mp4", "MPEG-4 video container (ISOBMFF)"),
    "mov": FormatSpec("mov", "video", "video/quicktime", "QuickTime / iPhone video (ISOBMFF)"),
    "3gp": FormatSpec("3gp", "video", "video/3gpp", "3GPP mobile video"),
    "avi": FormatSpec("avi", "video", "video/x-msvideo", "Audio Video Interleave (RIFF)"),
    "mkv": FormatSpec("mkv", "video", "video/x-matroska", "Matroska video (EBML)"),
    "webm": FormatSpec("webm", "video", "video/webm", "WebM video (EBML)"),
    "flv": FormatSpec("flv", "video", "video/x-flv", "Flash Video (FLV)"),
    "m4a": FormatSpec("m4a", "audio", "audio/mp4", "MPEG-4 audio / voice memo (ISOBMFF)"),
    "wav": FormatSpec("wav", "audio", "audio/wav", "Waveform Audio (RIFF)"),
    "mp3": FormatSpec("mp3", "audio", "audio/mpeg", "MPEG Layer III audio (ID3v2 / raw)"),
    "flac": FormatSpec("flac", "audio", "audio/flac", "Free Lossless Audio Codec"),
    "ogg": FormatSpec("ogg", "audio", "audio/ogg", "Ogg container (Vorbis / Opus / Theora)"),
    "aac": FormatSpec("aac", "audio", "audio/aac", "Advanced Audio Coding (ADTS)"),
}

# ---------------------------------------------------------------------------
# Magic-byte constants
# ---------------------------------------------------------------------------

FTYP_MAGIC = b"ftyp"  # located at offset + 4
RIFF_MAGIC = b"RIFF"
EBML_MAGIC = b"\x1a\x45\xdf\xa3"
FLV_MAGIC = b"FLV\x01"
ID3_MAGIC = b"ID3"
FLAC_MAGIC = b"fLaC"
OGG_MAGIC = b"OggS"

# Precompiled regex used on streaming disk chunks to locate candidate headers.
# We match exact container signatures + MP3/ADTS syncword starts.
HEADER_REGEX = re.compile(
    rb"(?P<ftyp>ftyp)"
    rb"|(?P<riff>RIFF)"
    rb"|(?P<ebml>\x1a\x45\xdf\xa3)"
    rb"|(?P<flv>FLV\x01)"
    rb"|(?P<id3>ID3)"
    rb"|(?P<flac>fLaC)"
    rb"|(?P<ogg>OggS)"
    rb"|(?P<mp3_sync>\xff[\xfb\xf3\xf2\xfa])"
    rb"|(?P<adts_sync>\xff[\xf1\xf9])"
)

# Any strong container magic used as a stop boundary for unbounded streams (FLAC / unknown-size MKV)
BOUNDARY_REGEX = re.compile(
    rb"RIFF|\x1a\x45\xdf\xa3|FLV\x01|fLaC|OggS|.{4}ftyp",
    re.DOTALL,
)

# ---------------------------------------------------------------------------
# Helper tables
# ---------------------------------------------------------------------------

ISOBMFF_KNOWN_BRANDS: dict[bytes, tuple[str, str, str]] = {
    b"isom": ("mp4", "video", "video/mp4"),
    b"iso2": ("mp4", "video", "video/mp4"),
    b"iso4": ("mp4", "video", "video/mp4"),
    b"iso5": ("mp4", "video", "video/mp4"),
    b"iso6": ("mp4", "video", "video/mp4"),
    b"mp41": ("mp4", "video", "video/mp4"),
    b"mp42": ("mp4", "video", "video/mp4"),
    b"mp71": ("mp4", "video", "video/mp4"),
    b"avc1": ("mp4", "video", "video/mp4"),
    b"av01": ("mp4", "video", "video/mp4"),
    b"hvc1": ("mp4", "video", "video/mp4"),
    b"hev1": ("mp4", "video", "video/mp4"),
    b"M4V ": ("mp4", "video", "video/mp4"),
    b"M4VH": ("mp4", "video", "video/mp4"),
    b"M4VP": ("mp4", "video", "video/mp4"),
    b"MSNV": ("mp4", "video", "video/mp4"),
    b"XAVC": ("mp4", "video", "video/mp4"),
    b"dash": ("mp4", "video", "video/mp4"),
    b"f4v ": ("mp4", "video", "video/mp4"),
    b"ndxc": ("mp4", "video", "video/mp4"),
    b"ndxh": ("mp4", "video", "video/mp4"),
    b"ndxs": ("mp4", "video", "video/mp4"),
    b"qt  ": ("mov", "video", "video/quicktime"),
    b"M4A ": ("m4a", "audio", "audio/mp4"),
    b"M4B ": ("m4a", "audio", "audio/mp4"),
    b"M4P ": ("m4a", "audio", "audio/mp4"),
    b"3gp1": ("3gp", "video", "video/3gpp"),
    b"3gp2": ("3gp", "video", "video/3gpp"),
    b"3gp3": ("3gp", "video", "video/3gpp"),
    b"3gp4": ("3gp", "video", "video/3gpp"),
    b"3gp5": ("3gp", "video", "video/3gpp"),
    b"3gp6": ("3gp", "video", "video/3gpp"),
    b"3gp7": ("3gp", "video", "video/3gpp"),
    b"3gp8": ("3gp", "video", "video/3gpp"),
    b"3gp9": ("3gp", "video", "video/3gpp"),
    b"3g2a": ("3gp", "video", "video/3gpp"),
    b"3g2b": ("3gp", "video", "video/3gpp"),
    b"3g2c": ("3gp", "video", "video/3gpp"),
}

ISOBMFF_TOP_LEVEL_BOXES: set[bytes] = {
    b"ftyp", b"styp", b"moov", b"mdat", b"free", b"skip", b"wide", b"udta",
    b"meta", b"uuid", b"moof", b"mfra", b"sidx", b"ssix", b"prft", b"pdin",
    b"emsg", b"beam", b"pnot", b"junk", b"pict", b"bloc", b"prhd", b"meco",
    b"mere", b"chpl", b"idat",
}

# MPEG Audio bitrate tables (kbps)
_MPEG1_L3_BITRATES = [0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0]
_MPEG2_L3_BITRATES = [0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0]
_MPEG1_SAMPLE_RATES = [44100, 48000, 32000]
_MPEG2_SAMPLE_RATES = [22050, 24000, 16000]
_MPEG25_SAMPLE_RATES = [11025, 12000, 8000]
_ADTS_SAMPLE_RATES = [
    96000, 88200, 64000, 48000, 44100, 32000, 24000,
    22050, 16000, 12000, 11025, 8000, 7350,
]


def _read_at(fh: BinaryIO, offset: int, length: int) -> bytes:
    if offset < 0 or length <= 0:
        return b""
    fh.seek(offset)
    return fh.read(length)


def _read_ebml_vint(data: bytes, pos: int, allow_unknown: bool = False) -> tuple[int | None, int]:
    """Decode an EBML variable-length integer. Returns (value_or_None_if_unknown, bytes_read)."""
    if pos >= len(data):
        return None, 0
    first = data[pos]
    if first == 0:
        return None, 0
    mask = 0x80
    length = 1
    while length <= 8 and not (first & mask):
        mask >>= 1
        length += 1
    if length > 8 or pos + length > len(data):
        return None, 0
    value = first & (mask - 1)
    for i in range(1, length):
        value = (value << 8) | data[pos + i]
    if allow_unknown:
        unknown_sentinel = (1 << (7 * length)) - 1
        if value == unknown_sentinel:
            return None, length
    return value, length


def _is_zero_block(buf: bytes) -> bool:
    return not buf or buf == b"\x00" * len(buf)


def _scan_bounded_end(
    fh: BinaryIO,
    start_pos: int,
    file_size: int,
    max_end: int,
    zero_gap_bytes: int = 32768,
    block_size: int = 65536,
) -> tuple[int, str]:
    """Scan forward until another strong container header, a large zero gap, or max_end."""
    pos = start_pos
    consecutive_zeros = 0
    while pos < max_end and pos < file_size:
        to_read = min(block_size, max_end - pos, file_size - pos)
        chunk = _read_at(fh, pos, to_read)
        if not chunk:
            break
        if _is_zero_block(chunk):
            consecutive_zeros += len(chunk)
            if consecutive_zeros >= zero_gap_bytes:
                return max(start_pos, pos + len(chunk) - consecutive_zeros), "Stopped at zeroed sector gap"
            pos += len(chunk)
            continue

        # Trim trailing zero run check inside partial blocks
        if consecutive_zeros > 0:
            consecutive_zeros = 0

        # Check for a strong foreign container signature
        match = BOUNDARY_REGEX.search(chunk)
        if match:
            hit_offset = pos + match.start()
            # Avoid false trigger on tiny slices right at start
            if hit_offset - start_pos >= 1024:
                # Verify ftyp/RIFF/OggS/etc. genuinely looks like a header
                matched_bytes = match.group(0)
                if matched_bytes.endswith(b"ftyp"):
                    brand = _read_at(fh, hit_offset + 8, 4)
                    if brand in ISOBMFF_KNOWN_BRANDS:
                        return hit_offset, "Stopped at next ISOBMFF container"
                elif matched_bytes == b"RIFF":
                    sub = _read_at(fh, hit_offset + 8, 4)
                    if sub in (b"WAVE", b"AVI "):
                        return hit_offset, "Stopped at next RIFF container"
                elif matched_bytes == b"OggS":
                    hdr = _read_at(fh, hit_offset + 4, 2)
                    if len(hdr) == 2 and hdr[0] == 0 and (hdr[1] & 0x02):
                        return hit_offset, "Stopped at next Ogg stream"
                else:
                    return hit_offset, "Stopped at next media signature"

        # Check if trailing part of chunk is a large zero gap
        stripped = chunk.rstrip(b"\x00")
        tail_zeros = len(chunk) - len(stripped)
        if tail_zeros >= zero_gap_bytes:
            return pos + len(stripped), "Stopped at zeroed sector gap"
        consecutive_zeros = tail_zeros
        pos += len(chunk)
    return min(pos, max_end, file_size), "Reached scan boundary"


# ---------------------------------------------------------------------------
# Structure-aware parsers
# ---------------------------------------------------------------------------

def parse_isobmff(
    fh: BinaryIO,
    ftyp_keyword_offset: int,
    file_size: int,
    max_file_size: int,
) -> CarveCandidate | None:
    """Parse MP4 / MOV / M4A / 3GP by walking consecutive top-level ISOBMFF boxes."""
    offset = ftyp_keyword_offset - 4
    if offset < 0 or offset + 16 > file_size:
        return None
    hdr = _read_at(fh, offset, 16)
    if len(hdr) < 16 or hdr[4:8] != b"ftyp":
        return None
    box_size = struct.unpack_from(">I", hdr, 0)[0]
    major_brand = hdr[8:12]
    if major_brand not in ISOBMFF_KNOWN_BRANDS:
        return None
    if box_size < 16 or box_size > 256:
        return None

    ext, media_type, mime_type = ISOBMFF_KNOWN_BRANDS[major_brand]

    # Walk top-level atoms
    pos = offset
    seen_boxes: list[bytes] = []
    max_end = min(file_size, offset + max_file_size)
    while pos + 8 <= max_end:
        bh = _read_at(fh, pos, 16)
        if len(bh) < 8:
            break
        size32 = struct.unpack_from(">I", bh, 0)[0]
        box_type = bh[4:8]
        if box_type not in ISOBMFF_TOP_LEVEL_BOXES:
            break

        if size32 == 1:
            if len(bh) < 16:
                break
            box_len = struct.unpack_from(">Q", bh, 8)[0]
            if box_len < 16:
                break
        elif size32 == 0:
            # Extends to EOF / end of container
            seen_boxes.append(box_type)
            pos = max_end
            break
        else:
            box_len = size32
            if box_len < 8:
                break

        if pos + box_len > max_end:
            # Partial trailing atom (common on formatted/corrupted SD cards)
            seen_boxes.append(box_type)
            pos = max_end
            break

        seen_boxes.append(box_type)
        pos += box_len

        # Guard against pathological infinite box loops
        if len(seen_boxes) > 2048:
            break

    total_size = pos - offset
    if total_size < 64:
        return None

    has_moov = b"moov" in seen_boxes
    has_mdat = b"mdat" in seen_boxes
    has_moof = b"moof" in seen_boxes
    if has_moov and has_mdat:
        confidence = 0.98
        note = f"Complete ISOBMFF ({major_brand.decode('ascii', 'ignore').strip()}: moov + mdat)"
    elif has_moov and has_moof:
        confidence = 0.95
        note = f"Fragmented ISOBMFF ({len(seen_boxes)} atoms)"
    elif has_mdat:
        confidence = 0.72
        note = "Missing moov atom (may be truncated or overwritten)"
    elif has_moov:
        confidence = 0.70
        note = "Header present (moov only, mdat missing)"
    else:
        return None

    return CarveCandidate(
        offset=offset,
        size=total_size,
        extension=ext,
        media_type=media_type,
        mime_type=mime_type,
        confidence=confidence,
        note=note,
    )


def parse_riff(
    fh: BinaryIO,
    offset: int,
    file_size: int,
    max_file_size: int,
) -> CarveCandidate | None:
    """Parse WAV and AVI RIFF containers using declared chunk size."""
    if offset + 20 > file_size:
        return None
    hdr = _read_at(fh, offset, 24)
    if len(hdr) < 20 or hdr[0:4] != b"RIFF":
        return None
    riff_size = struct.unpack_from("<I", hdr, 4)[0]
    form_type = hdr[8:12]
    first_subchunk = hdr[12:16]

    if form_type == b"WAVE":
        ext, media_type, mime_type = "wav", "audio", "audio/wav"
        valid_first = {b"fmt ", b"JUNK", b"bext", b"INFO", b"LIST", b"id3 ", b"ID3 ", b"cue "}
        if first_subchunk not in valid_first:
            return None
        # Confirm 'fmt ' chunk exists within first 4 KB
        probe = _read_at(fh, offset, min(4096, file_size - offset))
        if b"fmt " not in probe:
            return None
    elif form_type == b"AVI ":
        ext, media_type, mime_type = "avi", "video", "video/x-msvideo"
        if first_subchunk not in (b"LIST", b"JUNK"):
            return None
        probe = _read_at(fh, offset, min(4096, file_size - offset))
        if b"hdrl" not in probe and b"avih" not in probe:
            return None
    else:
        return None

    declared_total = riff_size + 8
    if declared_total < 44 or declared_total > max_file_size:
        return None

    actual_size = min(declared_total, file_size - offset)
    truncated = actual_size < declared_total
    confidence = 0.78 if truncated else 0.98
    note = (
        f"RIFF {form_type.decode('ascii').strip()} truncated ({actual_size}/{declared_total} bytes)"
        if truncated
        else f"Complete RIFF {form_type.decode('ascii').strip()} container"
    )

    return CarveCandidate(
        offset=offset,
        size=actual_size,
        extension=ext,
        media_type=media_type,
        mime_type=mime_type,
        confidence=confidence,
        note=note,
    )


def parse_ebml(
    fh: BinaryIO,
    offset: int,
    file_size: int,
    max_file_size: int,
) -> CarveCandidate | None:
    """Parse Matroska (MKV) and WebM EBML containers."""
    if offset + 32 > file_size:
        return None
    probe = _read_at(fh, offset, min(256, file_size - offset))
    if len(probe) < 32 or not probe.startswith(EBML_MAGIC):
        return None

    ebml_hdr_size, vlen = _read_ebml_vint(probe, 4)
    if ebml_hdr_size is None or ebml_hdr_size < 5 or ebml_hdr_size > 200:
        return None

    header_end = 4 + vlen + ebml_hdr_size
    if header_end > len(probe):
        return None
    header_body = probe[4 + vlen : header_end]

    # Locate DocType element (0x4282)
    doc_idx = header_body.find(b"\x42\x82")
    if doc_idx == -1:
        return None
    dt_size, dt_vlen = _read_ebml_vint(header_body, doc_idx + 2)
    if dt_size is None or dt_size <= 0 or dt_size > 32:
        return None
    doctype = header_body[doc_idx + 2 + dt_vlen : doc_idx + 2 + dt_vlen + dt_size]
    if b"webm" in doctype.lower():
        ext, mime_type = "webm", "video/webm"
    elif b"matroska" in doctype.lower():
        ext, mime_type = "mkv", "video/x-matroska"
    else:
        return None

    # Check Segment element (0x18538067) immediately after EBML header
    seg_offset = offset + header_end
    seg_hdr = _read_at(fh, seg_offset, 16)
    if len(seg_hdr) < 5 or not seg_hdr.startswith(b"\x18\x53\x80\x67"):
        return None

    seg_size, seg_vlen = _read_ebml_vint(seg_hdr, 4, allow_unknown=True)
    max_end = min(file_size, offset + max_file_size)

    if seg_size is not None and seg_size > 0:
        declared_end = seg_offset + 4 + seg_vlen + seg_size
        actual_end = min(declared_end, max_end)
        truncated = actual_end < declared_end
        confidence = 0.78 if truncated else 0.97
        note = (
            f"EBML {ext.upper()} truncated ({actual_end - offset}/{declared_end - offset} bytes)"
            if truncated
            else f"Complete EBML {ext.upper()} segment"
        )
    else:
        # Live/streaming MKV/WebM with unknown Segment size — scan to next container or zero gap
        actual_end, boundary_note = _scan_bounded_end(
            fh, seg_offset + 4 + seg_vlen, file_size, max_end
        )
        confidence = 0.80
        note = f"EBML {ext.upper()} (unknown segment length; {boundary_note.lower()})"

    total_size = actual_end - offset
    if total_size < 128:
        return None

    return CarveCandidate(
        offset=offset,
        size=total_size,
        extension=ext,
        media_type="video",
        mime_type=mime_type,
        confidence=confidence,
        note=note,
    )


def parse_flv(
    fh: BinaryIO,
    offset: int,
    file_size: int,
    max_file_size: int,
) -> CarveCandidate | None:
    """Parse Flash Video (FLV) by walking consecutive FLV tags."""
    if offset + 24 > file_size:
        return None
    hdr = _read_at(fh, offset, 9)
    if len(hdr) < 9 or hdr[0:4] != FLV_MAGIC:
        return None
    flags = hdr[4]
    if flags == 0 or (flags & ~0x05) != 0:
        return None
    data_offset = struct.unpack_from(">I", hdr, 5)[0]
    if data_offset < 9 or data_offset > 128:
        return None

    pos = offset + data_offset
    max_end = min(file_size, offset + max_file_size)
    expected_prev_size = 0
    tag_count = 0

    while pos + 4 <= max_end:
        prev_raw = _read_at(fh, pos, 4)
        if len(prev_raw) < 4:
            break
        prev_size = struct.unpack_from(">I", prev_raw, 0)[0]
        if prev_size != expected_prev_size:
            break
        pos += 4
        if pos + 11 > max_end:
            break
        tag_hdr = _read_at(fh, pos, 11)
        if len(tag_hdr) < 11:
            break
        tag_type = tag_hdr[0]
        if tag_type not in (8, 9, 18):
            break
        data_size = (tag_hdr[1] << 16) | (tag_hdr[2] << 8) | tag_hdr[3]
        stream_id = (tag_hdr[8] << 16) | (tag_hdr[9] << 8) | tag_hdr[10]
        if stream_id != 0:
            break
        tag_total = 11 + data_size
        if pos + tag_total > max_end:
            break
        pos += tag_total
        expected_prev_size = tag_total
        tag_count += 1
        if tag_count > 500_000:
            break

    # Include final PreviousTagSize if present and matches
    if tag_count >= 2 and pos + 4 <= max_end:
        final_prev = _read_at(fh, pos, 4)
        if len(final_prev) == 4 and struct.unpack_from(">I", final_prev, 0)[0] == expected_prev_size:
            pos += 4

    if tag_count < 2:
        return None

    return CarveCandidate(
        offset=offset,
        size=pos - offset,
        extension="flv",
        media_type="video",
        mime_type="video/x-flv",
        confidence=0.95 if tag_count >= 5 else 0.80,
        note=f"FLV container ({tag_count} valid tags)",
    )


def parse_ogg(
    fh: BinaryIO,
    offset: int,
    file_size: int,
    max_file_size: int,
) -> CarveCandidate | None:
    """Parse Ogg container streams by following consecutive OggS pages for the same serial."""
    if offset + 28 > file_size:
        return None
    hdr = _read_at(fh, offset, 27)
    if len(hdr) < 27 or hdr[0:4] != OGG_MAGIC:
        return None
    version = hdr[4]
    header_type = hdr[5]
    if version != 0 or header_type > 0x07 or not (header_type & 0x02):
        # Must start on a BOS (Beginning of Stream) page
        return None
    stream_serial = struct.unpack_from("<I", hdr, 14)[0]

    pos = offset
    max_end = min(file_size, offset + max_file_size)
    pages = 0
    saw_eos = False
    has_video_codec = False

    while pos + 27 <= max_end:
        ph = _read_at(fh, pos, 27)
        if len(ph) < 27 or ph[0:4] != OGG_MAGIC or ph[4] != 0:
            break
        ptype = ph[5]
        serial = struct.unpack_from("<I", ph, 14)[0]
        if pages > 0 and serial != stream_serial:
            # Allow multiplexed Ogg pages only if it's a BOS for a companion track early in file
            if not (pages <= 4 and (ptype & 0x02)):
                break
        n_segments = ph[26]
        if pos + 27 + n_segments > max_end:
            break
        seg_table = _read_at(fh, pos + 27, n_segments)
        if len(seg_table) < n_segments:
            break
        payload_len = sum(seg_table)
        page_end = pos + 27 + n_segments + payload_len
        if page_end > max_end:
            break
        if pages == 0:
            bos_payload = _read_at(fh, pos + 27 + n_segments, min(16, payload_len))
            if b"theora" in bos_payload.lower() or b"vp80" in bos_payload.lower():
                has_video_codec = True
        pages += 1
        pos = page_end
        if (ptype & 0x04) and serial == stream_serial:
            saw_eos = True
            break
        if pages > 200_000:
            break

    if pages < 2 or pos - offset < 256:
        return None

    media_type = "video" if has_video_codec else "audio"
    mime_type = "video/ogg" if has_video_codec else "audio/ogg"
    confidence = 0.96 if saw_eos else 0.78
    note = f"Ogg stream ({pages} pages, {'complete EOS' if saw_eos else 'missing EOS'})"

    return CarveCandidate(
        offset=offset,
        size=pos - offset,
        extension="ogg",
        media_type=media_type,
        mime_type=mime_type,
        confidence=confidence,
        note=note,
    )


def parse_flac(
    fh: BinaryIO,
    offset: int,
    file_size: int,
    max_file_size: int,
) -> CarveCandidate | None:
    """Parse FLAC stream header and metadata blocks, then bound audio frames cleanly."""
    if offset + 42 > file_size:
        return None
    magic = _read_at(fh, offset, 8)
    if len(magic) < 8 or magic[0:4] != FLAC_MAGIC:
        return None
    # First metadata block MUST be STREAMINFO (type 0, length 34)
    first_type = magic[4] & 0x7F
    first_len = (magic[5] << 16) | (magic[6] << 8) | magic[7]
    if first_type != 0 or first_len != 34:
        return None

    pos = offset + 4
    max_end = min(file_size, offset + max_file_size)
    is_last = False
    meta_blocks = 0

    while not is_last and pos + 4 <= max_end:
        bh = _read_at(fh, pos, 4)
        if len(bh) < 4:
            return None
        is_last = bool(bh[0] & 0x80)
        btype = bh[0] & 0x7F
        blen = (bh[1] << 16) | (bh[2] << 8) | bh[3]
        if btype == 127 or blen > 16 * 1024 * 1024:
            return None
        pos += 4 + blen
        meta_blocks += 1
        if meta_blocks > 64 or pos >= max_end:
            return None

    if not is_last:
        return None

    # After metadata blocks, FLAC frames start with 0xFFF8 or 0xFFF9 sync code
    audio_sync = _read_at(fh, pos, 2)
    if len(audio_sync) < 2 or audio_sync[0] != 0xFF or (audio_sync[1] & 0xFE) != 0xF8:
        return None

    end_pos, boundary_note = _scan_bounded_end(fh, pos + 2, file_size, max_end)
    total_size = end_pos - offset
    if total_size < 1024:
        return None

    return CarveCandidate(
        offset=offset,
        size=total_size,
        extension="flac",
        media_type="audio",
        mime_type="audio/flac",
        confidence=0.90,
        note=f"FLAC stream ({meta_blocks} metadata blocks; {boundary_note.lower()})",
    )


def _parse_mpeg_l3_frame(b4: bytes) -> tuple[int, int, int] | None:
    """Return (frame_len, mpeg_version_code, sample_rate) for an MPEG Layer III frame header."""
    if len(b4) < 4:
        return None
    val = struct.unpack_from(">I", b4, 0)[0]
    if (val >> 21) != 0x7FF:
        return None
    ver_id = (val >> 19) & 0x03  # 3=MPEG1, 2=MPEG2, 0=MPEG2.5, 1=reserved
    layer = (val >> 17) & 0x03   # 1=Layer III
    br_idx = (val >> 12) & 0x0F
    sr_idx = (val >> 10) & 0x03
    padding = (val >> 9) & 0x01
    if ver_id == 1 or layer != 1 or br_idx in (0, 15) or sr_idx == 3:
        return None
    if ver_id == 3:
        bitrate = _MPEG1_L3_BITRATES[br_idx] * 1000
        sample_rate = _MPEG1_SAMPLE_RATES[sr_idx]
        frame_len = (144 * bitrate) // sample_rate + padding
    elif ver_id == 2:
        bitrate = _MPEG2_L3_BITRATES[br_idx] * 1000
        sample_rate = _MPEG2_SAMPLE_RATES[sr_idx]
        frame_len = (72 * bitrate) // sample_rate + padding
    else:
        bitrate = _MPEG2_L3_BITRATES[br_idx] * 1000
        sample_rate = _MPEG25_SAMPLE_RATES[sr_idx]
        frame_len = (72 * bitrate) // sample_rate + padding

    if frame_len < 24 or frame_len > 2880:
        return None
    return frame_len, ver_id, sample_rate


def _walk_mp3_frames(
    fh: BinaryIO,
    start_pos: int,
    max_end: int,
    min_frames: int,
) -> tuple[int, int, int]:
    """Walk contiguous MPEG Layer III frames. Returns (end_pos, frame_count, sample_rate)."""
    pos = start_pos
    frames = 0
    expected_ver: int | None = None
    expected_sr: int | None = None

    while pos + 4 <= max_end:
        hdr = _read_at(fh, pos, 4)
        parsed = _parse_mpeg_l3_frame(hdr)
        if parsed is None:
            break
        flen, ver, sr = parsed
        if expected_ver is None:
            expected_ver, expected_sr = ver, sr
        elif ver != expected_ver or sr != expected_sr:
            break
        if pos + flen > max_end:
            break
        pos += flen
        frames += 1
        if frames > 500_000:
            break

    if frames < min_frames:
        return start_pos, 0, 0
    # Include trailing ID3v1 128-byte tag if present
    if pos + 128 <= max_end and _read_at(fh, pos, 3) == b"TAG":
        pos += 128
    return pos, frames, expected_sr or 0


def parse_mp3_id3(
    fh: BinaryIO,
    offset: int,
    file_size: int,
    max_file_size: int,
) -> CarveCandidate | None:
    """Parse ID3v2-tagged MP3 files and verify contiguous MPEG Layer III frames follow."""
    if offset + 16 > file_size:
        return None
    hdr = _read_at(fh, offset, 10)
    if len(hdr) < 10 or hdr[0:3] != ID3_MAGIC:
        return None
    major, minor, flags = hdr[3], hdr[4], hdr[5]
    if major not in (2, 3, 4) or minor == 0xFF:
        return None
    if flags & 0x0F:
        return None
    s0, s1, s2, s3 = hdr[6], hdr[7], hdr[8], hdr[9]
    if (s0 | s1 | s2 | s3) & 0x80:
        return None
    tag_size = (s0 << 21) | (s1 << 14) | (s2 << 7) | s3
    footer = 10 if (flags & 0x10) else 0
    if tag_size > 32 * 1024 * 1024:
        return None

    audio_start = offset + 10 + tag_size + footer
    max_end = min(file_size, offset + max_file_size)
    if audio_start + 32 > max_end:
        return None

    # Allow minor zero padding after ID3v2 tag
    probe = _read_at(fh, audio_start, min(512, max_end - audio_start))
    pad = 0
    while pad < len(probe) and probe[pad] == 0:
        pad += 1
    frame_start = audio_start + pad

    end_pos, frames, sr = _walk_mp3_frames(fh, frame_start, max_end, min_frames=4)
    if frames == 0:
        return None

    return CarveCandidate(
        offset=offset,
        size=end_pos - offset,
        extension="mp3",
        media_type="audio",
        mime_type="audio/mpeg",
        confidence=0.96 if frames >= 12 else 0.85,
        note=f"MP3 (ID3v2.{major}, {frames} MPEG frames, {sr} Hz)",
    )


def parse_mp3_raw(
    fh: BinaryIO,
    offset: int,
    file_size: int,
    max_file_size: int,
) -> CarveCandidate | None:
    """Parse raw headerless MPEG Layer III streams (strict ≥6 consecutive frames)."""
    if offset + 256 > file_size:
        return None
    max_end = min(file_size, offset + max_file_size)
    end_pos, frames, sr = _walk_mp3_frames(fh, offset, max_end, min_frames=6)
    if frames == 0:
        return None

    return CarveCandidate(
        offset=offset,
        size=end_pos - offset,
        extension="mp3",
        media_type="audio",
        mime_type="audio/mpeg",
        confidence=0.88 if frames >= 20 else 0.72,
        note=f"Raw MP3 ({frames} consecutive MPEG frames, {sr} Hz)",
    )


def _parse_adts_frame(b7: bytes) -> tuple[int, int, int, int] | None:
    """Return (frame_len, profile, sample_rate_idx, channels) for an ADTS AAC frame."""
    if len(b7) < 7:
        return None
    if b7[0] != 0xFF or (b7[1] & 0xF6) != 0xF0:
        return None
    profile = (b7[2] >> 6) & 0x03
    sr_idx = (b7[2] >> 2) & 0x0F
    if sr_idx >= len(_ADTS_SAMPLE_RATES):
        return None
    channels = ((b7[2] & 0x01) << 2) | ((b7[3] >> 6) & 0x03)
    frame_len = ((b7[3] & 0x03) << 11) | (b7[4] << 3) | ((b7[5] >> 5) & 0x07)
    if frame_len < 7 or frame_len > 8192:
        return None
    return frame_len, profile, sr_idx, channels


def parse_adts(
    fh: BinaryIO,
    offset: int,
    file_size: int,
    max_file_size: int,
) -> CarveCandidate | None:
    """Parse raw ADTS AAC streams requiring ≥8 consistent consecutive frames."""
    if offset + 64 > file_size:
        return None
    max_end = min(file_size, offset + max_file_size)
    pos = offset
    frames = 0
    sig: tuple[int, int, int] | None = None

    while pos + 7 <= max_end:
        hdr = _read_at(fh, pos, 7)
        parsed = _parse_adts_frame(hdr)
        if parsed is None:
            break
        flen, prof, sr_idx, ch = parsed
        cur_sig = (prof, sr_idx, ch)
        if sig is None:
            sig = cur_sig
        elif cur_sig != sig:
            break
        if pos + flen > max_end:
            break
        pos += flen
        frames += 1
        if frames > 500_000:
            break

    if frames < 8 or sig is None:
        return None

    sr = _ADTS_SAMPLE_RATES[sig[1]]
    return CarveCandidate(
        offset=offset,
        size=pos - offset,
        extension="aac",
        media_type="audio",
        mime_type="audio/aac",
        confidence=0.86 if frames >= 20 else 0.72,
        note=f"AAC ADTS ({frames} frames, {sr} Hz, {sig[2]}ch)",
    )


# Dispatch table keyed by HEADER_REGEX named group
PARSERS: dict[str, Callable[[BinaryIO, int, int, int], CarveCandidate | None]] = {
    "ftyp": parse_isobmff,
    "riff": parse_riff,
    "ebml": parse_ebml,
    "flv": parse_flv,
    "id3": parse_mp3_id3,
    "flac": parse_flac,
    "ogg": parse_ogg,
    "mp3_sync": parse_mp3_raw,
    "adts_sync": parse_adts,
}
