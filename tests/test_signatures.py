"""Unit tests for video & audio structure-aware carving parsers."""

from __future__ import annotations

import io
import struct
import wave

from mediasalvage.signatures import (
    parse_adts,
    parse_flv,
    parse_isobmff,
    parse_mp3_id3,
    parse_ogg,
    parse_riff,
)


def _build_wav(frames: int = 4410) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wf:
        wf.setnchannels(1)
        wf.setsampwidth(2)
        wf.setframerate(44100)
        wf.writeframes(b"\x01\x00" * frames)
    return buf.getvalue()


def _build_fake_mp4() -> bytes:
    ftyp = struct.pack(">I4s4sI4s", 20, b"ftyp", b"isom", 0x200, b"isom")
    moov_payload = b"\x00" * 64
    moov = struct.pack(">I4s", 8 + len(moov_payload), b"moov") + moov_payload
    mdat_payload = b"\xAB" * 2048
    mdat = struct.pack(">I4s", 8 + len(mdat_payload), b"mdat") + mdat_payload
    return ftyp + moov + mdat


def _build_fake_m4a() -> bytes:
    ftyp = struct.pack(">I4s4sI4s", 20, b"ftyp", b"M4A ", 0, b"M4A ")
    moov = struct.pack(">I4s", 40, b"moov") + b"\x00" * 32
    mdat = struct.pack(">I4s", 1032, b"mdat") + b"\x22" * 1024
    return ftyp + moov + mdat


def _build_fake_flv() -> bytes:
    hdr = b"FLV\x01\x05" + struct.pack(">I", 9)
    tag1_data = b"\x00" * 32
    tag1 = bytes([18]) + len(tag1_data).to_bytes(3, "big") + b"\x00" * 7 + tag1_data
    tag2_data = b"\x11" * 48
    tag2 = bytes([9]) + len(tag2_data).to_bytes(3, "big") + b"\x00" * 7 + tag2_data
    return (
        hdr
        + struct.pack(">I", 0)
        + tag1
        + struct.pack(">I", len(tag1))
        + tag2
        + struct.pack(">I", len(tag2))
    )


def _build_fake_ogg(serial: int = 12345) -> bytes:
    def page(header_type: int, seq: int, payload: bytes) -> bytes:
        nseg = 1
        assert len(payload) < 255
        return (
            b"OggS"
            + bytes([0, header_type])
            + struct.pack("<QIII", seq * 100, serial, seq, 0)
            + bytes([nseg, len(payload)])
            + payload
        )

    p0 = page(0x02, 0, b"\x01vorbis" + b"\x00" * 120)
    p1 = page(0x00, 1, b"\xAA" * 160)
    p2 = page(0x04, 2, b"\xBB" * 120)
    return p0 + p1 + p2


def _build_fake_mp3_with_id3(num_frames: int = 12) -> bytes:
    # MPEG1 Layer III, 128 kbps (idx=9), 44100 Hz (idx=0), no padding -> 417 bytes/frame
    frame_hdr = struct.pack(">I", 0xFFFB9000)
    frame = frame_hdr + (b"\x55" * (417 - 4))
    tag_body = b"TIT2" + struct.pack(">I", 4) + b"\x00\x00test"
    size = len(tag_body)
    synchsafe = bytes([(size >> 21) & 0x7F, (size >> 14) & 0x7F, (size >> 7) & 0x7F, size & 0x7F])
    id3 = b"ID3\x03\x00\x00" + synchsafe + tag_body
    return id3 + (frame * num_frames)


def _build_fake_adts(num_frames: int = 12) -> bytes:
    # AAC LC (profile=1), 44100 Hz (sr_idx=4), stereo (ch=2), frame_len=64
    flen = 64
    b0 = 0xFF
    b1 = 0xF1
    b2 = (1 << 6) | (4 << 2) | (0)
    b3 = (2 << 6) | ((flen >> 11) & 0x03)
    b4 = (flen >> 3) & 0xFF
    b5 = ((flen & 0x07) << 5) | 0x1F
    b6 = 0xFC
    frame = bytes([b0, b1, b2, b3, b4, b5, b6]) + (b"\x33" * (flen - 7))
    return frame * num_frames


def test_parse_riff_wav_exact_length():
    wav = _build_wav()
    blob = b"\x00" * 512 + wav + b"\xFF" * 1024
    cand = parse_riff(io.BytesIO(blob), 512, len(blob), 10 * 1024 * 1024)
    assert cand is not None
    assert cand.extension == "wav"
    assert cand.media_type == "audio"
    assert cand.size == len(wav)
    assert cand.confidence >= 0.95


def test_parse_isobmff_mp4_and_m4a():
    mp4 = _build_fake_mp4()
    blob = b"\xAA" * 1024 + mp4 + b"\x00" * 2048
    cand = parse_isobmff(io.BytesIO(blob), 1024 + 4, len(blob), 10 * 1024 * 1024)
    assert cand is not None
    assert cand.extension == "mp4"
    assert cand.size == len(mp4)
    assert cand.confidence >= 0.95

    m4a = _build_fake_m4a()
    blob2 = b"\x00" * 512 + m4a + b"\xCC" * 512
    cand2 = parse_isobmff(io.BytesIO(blob2), 512 + 4, len(blob2), 10 * 1024 * 1024)
    assert cand2 is not None
    assert cand2.extension == "m4a"
    assert cand2.media_type == "audio"
    assert cand2.size == len(m4a)


def test_parse_flv_tag_walk():
    flv = _build_fake_flv()
    blob = b"\x00" * 256 + flv + b"\xEE" * 512
    cand = parse_flv(io.BytesIO(blob), 256, len(blob), 10 * 1024 * 1024)
    assert cand is not None
    assert cand.extension == "flv"
    assert cand.size == len(flv)


def test_parse_ogg_bos_to_eos():
    ogg = _build_fake_ogg()
    blob = b"\x00" * 128 + ogg + b"\xFF" * 512
    cand = parse_ogg(io.BytesIO(blob), 128, len(blob), 10 * 1024 * 1024)
    assert cand is not None
    assert cand.extension == "ogg"
    assert cand.size == len(ogg)
    assert "EOS" in cand.note


def test_parse_mp3_id3_frames():
    mp3 = _build_fake_mp3_with_id3(14)
    blob = b"\x00" * 512 + mp3 + b"\x00" * 512
    cand = parse_mp3_id3(io.BytesIO(blob), 512, len(blob), 10 * 1024 * 1024)
    assert cand is not None
    assert cand.extension == "mp3"
    assert cand.size == len(mp3)


def test_parse_adts_aac():
    aac = _build_fake_adts(12)
    blob = b"\x00" * 512 + aac + b"\x99" * 512
    cand = parse_adts(io.BytesIO(blob), 512, len(blob), 10 * 1024 * 1024)
    assert cand is not None
    assert cand.extension == "aac"
    assert cand.size == len(aac)
