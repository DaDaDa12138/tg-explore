"""Watch-source integrity gate: ISO-BMFF truncation detection."""
from __future__ import annotations

import struct

import pytest
from app.library import integrity


def box(name: bytes, payload: bytes = b"") -> bytes:
    return struct.pack(">I", 8 + len(payload)) + name + payload


def ftyp() -> bytes:
    return box(b"ftyp", b"isom" + struct.pack(">I", 512) + b"isomiso2avc1mp41")


def valid_mp4(size: int = 128 * 1024) -> bytes:
    head = ftyp() + box(b"moov", b"\x00" * 32)
    rest = size - len(head)
    # size 0 means "this box runs to EOF", the way a muxer writes mdat last.
    return head + struct.pack(">I", 0) + b"mdat" + b"\x00" * (rest - 8)


def truncated_mp4(size: int = 128 * 1024) -> bytes:
    head = ftyp()
    # mdat claims far more than the file holds: the writer stopped mid-copy.
    return head + struct.pack(">I", size * 4) + b"mdat" + b"\x00" * (size - len(head) - 8)


def test_valid_file_passes(tmp_path):
    path = tmp_path / "ok.mp4"
    path.write_bytes(valid_mp4())
    assert integrity.mp4_truncation(path) is None
    assert integrity.problem(path, ext=".mp4", size=path.stat().st_size) is None


def test_prefix_with_overlong_box_is_reported(tmp_path):
    path = tmp_path / "cut.mp4"
    path.write_bytes(truncated_mp4())
    reason = integrity.mp4_truncation(path)
    assert reason is not None
    assert "past EOF" in reason


def test_missing_index_is_reported(tmp_path):
    path = tmp_path / "noindex.mp4"
    path.write_bytes(ftyp() + struct.pack(">I", 0) + b"mdat" + b"\x00" * 4096)
    reason = integrity.mp4_truncation(path)
    assert reason is not None
    assert "moov" in reason


def test_64bit_box_size_is_understood(tmp_path):
    payload = b"\x00" * 64
    big = struct.pack(">I", 1) + b"mdat" + struct.pack(">Q", 16 + len(payload)) + payload
    path = tmp_path / "big.mp4"
    path.write_bytes(ftyp() + box(b"moov") + big)
    assert integrity.mp4_truncation(path) is None


def test_non_media_and_tiny_files_are_skipped(tmp_path):
    path = tmp_path / "note.md"
    path.write_bytes(b"hello")
    assert integrity.problem(path, ext=".md", size=5) is None
    assert integrity.problem(path, ext=".mp4", size=5) is None
    assert integrity.problem(path, ext=".mp4", size=5, mode=integrity.MODE_OFF) is None


def test_off_mode_skips_a_broken_file(tmp_path):
    path = tmp_path / "cut.mp4"
    path.write_bytes(truncated_mp4())
    size = path.stat().st_size
    assert integrity.problem(path, ext=".mp4", size=size, mode=integrity.MODE_OFF) is None
    assert integrity.problem(path, ext=".MP4", size=size) is not None
    assert integrity.problem(path, ext="mp4", size=size) is not None
    assert integrity.checked_ext("mp4") and integrity.checked_ext(".MOV")
    assert not integrity.checked_ext("mkv")


def test_not_an_iso_file_is_reported(tmp_path):
    path = tmp_path / "fake.mp4"
    path.write_bytes(b"\x00" * 4096)
    reason = integrity.mp4_truncation(path)
    assert reason is not None
    assert "invalid box type" in reason


@pytest.mark.parametrize("size", [integrity.MIN_CHECK_BYTES, 2 * 1024 * 1024])
def test_threshold_boundary(tmp_path, size):
    path = tmp_path / "ok.mp4"
    path.write_bytes(valid_mp4(size))
    assert integrity.problem(path, ext=".mp4", size=size) is None



def padded_mp4(size: int = 128 * 1024, filler: int = 110) -> bytes:
    """A complete file followed by the filler aggregator releases append.

    The real 2026-12-08 samples ended with ninety ``i`` bytes and a long digit
    run right after mdat; read as a box header that filler "declared" 900 MB.
    """
    padding = b"i" * (filler - 90) + b"x363676655841836806979753954128628826933577600707"
    head = ftyp() + box(b"moov", b"\x00" * 32)
    body = size - len(head) - len(padding)
    return head + struct.pack(">I", body) + b"mdat" + b"\x00" * (body - 8) + padding


def test_trailing_padding_is_not_a_truncation(tmp_path):
    path = tmp_path / "padded.mp4"
    path.write_bytes(padded_mp4())
    assert integrity.mp4_truncation(path) is None
    assert integrity.problem(path, ext=".mp4", size=path.stat().st_size) is None


def test_padding_that_looks_like_a_header_is_ignored(tmp_path):
    path = tmp_path / "padded_digits.mp4"
    body = ftyp() + box(b"moov", b"\x00" * 32) + struct.pack(">I", 4096) + b"mdat" + b"\x00" * 4088
    # 110 bytes of digits: 0x30303037 reads as a 4-byte size and 0307 as a type.
    path.write_bytes(body + b"0307000000000000000000000000000000" * 3)
    assert integrity.mp4_truncation(path) is None


def test_huge_trailing_block_is_still_reported(tmp_path):
    path = tmp_path / "junk.mp4"
    body = ftyp() + box(b"moov", b"\x00" * 32) + struct.pack(">I", 4096) + b"mdat" + b"\x00" * 4088
    path.write_bytes(body + b"Z" * (integrity.TRAILING_LIMIT + 1))
    reason = integrity.mp4_truncation(path)
    assert reason is not None
    assert "trailing data" in reason
