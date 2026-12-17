"""Pure helpers for the media library upload path.

Part sizing is the one place where Telegram's real limit matters: it caps the
number of parts per file (4000 regular, 8000 Premium), not the byte size. A
1900 MiB part is 3800 parts at 512 KB, safely under the regular ceiling; 3900 MiB
is 7800 parts under the Premium one.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path

log = logging.getLogger(__name__)

MIB = 1024 * 1024
GIB = 1024 * MIB
PART_CEILING_REGULAR = 1900 * MIB
PART_CEILING_PREMIUM = 3900 * MIB
MIN_PART_BYTES = 8 * MIB
HASH_BUFFER = 4 * MIB
# Telegram renders a document as a playable video only when it carries a
# DocumentAttributeVideo. A single MP4/MOV can be sent that way without touching
# its bytes; split parts are byte ranges, not standalone movies.
VIDEO_MESSAGE_EXT = frozenset({"mp4", "m4v", "mov"})
VIDEO_MIME = {"mp4": "video/mp4", "m4v": "video/mp4", "mov": "video/quicktime"}


@dataclass(frozen=True)
class VideoMeta:
    duration: int
    width: int
    height: int


def video_mime(ext: str) -> str:
    return VIDEO_MIME.get((ext or "").lower().lstrip("."), "video/mp4")


def can_send_as_video(media_kind: str, count: int, ext: str) -> bool:
    """Only whole MP4/MOV files are candidates; split parts and images are not."""
    return (
        media_kind == "video"
        and int(count) == 1
        and (ext or "").lower().lstrip(".") in VIDEO_MESSAGE_EXT
    )


def probe_video(path: str) -> VideoMeta | None:
    """Read duration and dimensions from the container header without transcoding.

    Hachoir is pure Python, so the deployment image does not need ffmpeg. Any
    malformed/unsupported file falls back to a document rather than failing the
    upload: the bytes are already verified, and a file is better than no delivery.
    """
    try:
        from hachoir.metadata import extractMetadata
        from hachoir.parser import createParser
    except ImportError:  # pragma: no cover - deployment installs the dependency
        return None
    try:
        parser = createParser(path)
        if parser is None:
            return None
        with parser:
            metadata = extractMetadata(parser)
        if metadata is None:
            return None
        duration = metadata.get("duration") if metadata.has("duration") else None
        width = int(metadata.get("width") or 0) if metadata.has("width") else 0
        height = int(metadata.get("height") or 0) if metadata.has("height") else 0
        if isinstance(duration, timedelta):
            seconds = int(duration.total_seconds())
        elif duration is not None:
            seconds = int(float(duration))
        else:
            seconds = 0
        if seconds <= 0 or width <= 0 or height <= 0:
            return None
        return VideoMeta(duration=seconds, width=width, height=height)
    except Exception as exc:  # hachoir raises parser-specific exceptions
        log.debug("video probe failed for %s: %s", path, exc)
        return None


def choose_part_bytes(configured: int, *, premium: bool, max_upload_bytes: int) -> int:
    """Choose a safe application-level part size.

    The account ceiling is a hard capability. If it is too small to hold the
    minimum part plus the upload envelope, fail loudly instead of silently
    raising the configured size above what the account can send.
    """
    ceiling = PART_CEILING_PREMIUM if premium else PART_CEILING_REGULAR
    limit = int(max_upload_bytes or (4 * GIB if premium else 2 * GIB))
    if limit <= 0:
        raise ValueError("account upload limit is invalid")
    cap = limit - 64 * MIB
    if cap < MIN_PART_BYTES:
        raise ValueError(
            f"account upload limit {limit} is too small for a {MIN_PART_BYTES} byte part"
        )
    if configured and configured < 0:
        raise ValueError("configured part size is invalid")
    if configured and configured < MIN_PART_BYTES:
        raise ValueError(f"configured part size must be at least {MIN_PART_BYTES} bytes")
    if configured:
        # A configured value is a preference, never a way past Telegram's ceiling.
        return min(ceiling, cap, int(configured))
    return min(ceiling, cap)


def part_count(size: int, part_bytes: int) -> int:
    if size <= 0:
        return 1
    return max(1, (int(size) + int(part_bytes) - 1) // int(part_bytes))


def _hash_sync(path: str, offset: int = 0, length: int | None = None) -> str:
    size = os.path.getsize(path)
    offset = int(offset)
    if offset < 0:
        raise ValueError("hash offset must not be negative")
    if length is None:
        remaining = size - offset
    else:
        remaining = int(length)
        if remaining < 0:
            raise ValueError("hash length must not be negative")
    if offset > size or offset + remaining > size:
        raise ValueError(f"hash range {offset}+{remaining} exceeds file size {size}")
    expected = remaining
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        handle.seek(offset)
        while remaining > 0:
            block = handle.read(min(HASH_BUFFER, remaining))
            if not block:
                raise ValueError(
                    f"short read at {offset + expected - remaining}: "
                    f"expected {expected}, got {expected - remaining}"
                )
            digest.update(block)
            remaining -= len(block)
    return digest.hexdigest()


async def sha256_file(path: str) -> str:
    return await asyncio.to_thread(_hash_sync, path)


async def sha256_range(path: str, offset: int, length: int) -> str:
    return await asyncio.to_thread(_hash_sync, path, offset, length)


def part_name(file_name: str, idx: int, total: int) -> str:
    suffix = f".part{idx + 1:03d}"
    keep = max(8, 200 - len(suffix))
    return f"{file_name[:keep]}{suffix}"


def file_version(size: int, mtime_ns: int) -> str:
    """A bounded version tag for one file identity (size + nanosecond mtime)."""
    return hashlib.sha256(f"{int(size)}:{int(mtime_ns)}".encode("ascii")).hexdigest()[:12]


def part_fingerprint(
    file_id: int,
    idx: int,
    total: int,
    offset: int,
    length: int,
    version: str,
    channel_id: int = 0,
) -> str:
    raw = f"{int(file_id)}:{int(idx)}:{int(total)}:{int(offset)}:{int(length)}:{version}:{int(channel_id or 0)}"
    return hashlib.sha256(raw.encode("ascii")).hexdigest()


def part_random_id(
    file_id: int,
    idx: int,
    total: int,
    offset: int,
    length: int,
    version: str,
    channel_id: int = 0,
) -> int:
    """Deterministic signed 64-bit random_id for one logical part send."""
    digest = hashlib.sha256(
        ("tgcopy-send:" + part_fingerprint(file_id, idx, total, offset, length, version, channel_id)).encode("ascii")
    ).digest()
    value = int.from_bytes(digest[:8], "big", signed=True)
    return value or 1


def part_caption(
    rel_path: str,
    idx: int,
    total: int,
    length: int,
    sha256: str,
    version: str | None = None,
) -> str:
    # Telegram captions are limited to 1024 characters; the path is the only
    # unbounded piece and the token is what recovery actually searches for.
    path = rel_path[:900]
    suffix = f" v={version}" if version else ""
    return (
        f"{path}\n"
        f"part {idx + 1}/{total} · {length} bytes\n"
        f"#tgcopy k={sha256[:16]} p={idx + 1}/{total} s={length}{suffix}"
    )


def caption_identity_matches(
    caption: str,
    rel_path: str,
    idx: int,
    total: int,
    length: int,
    sha256: str = "",
) -> bool:
    """Structural caption check for import; version is optional for old parts."""
    import re

    lines = [line.strip() for line in (caption or "").splitlines() if line.strip()]
    if len(lines) < 3:
        return False
    if lines[0] != rel_path[:900]:
        return False
    if lines[1] != f"part {idx + 1}/{total} · {length} bytes":
        return False
    match = re.search(
        r"#tgcopy\s+k=([0-9a-fA-F]{1,64})\s+p=(\d+)/(\d+)\s+s=(\d+)", lines[-1]
    )
    if not match:
        return False
    token, part_idx, part_total, part_size = match.groups()
    if sha256 and not sha256.lower().startswith(token.lower()):
        return False
    return int(part_idx) == idx + 1 and int(part_total) == total and int(part_size) == length


def caption_matches_part(
    caption: str,
    rel_path: str,
    idx: int,
    total: int,
    length: int,
    token: str,
    version: str | None,
) -> bool:
    return caption == part_caption(rel_path, idx, total, length, token, version)


def library_file_mime(name: str) -> str:
    import mimetypes

    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def ensure_under_root(root: Path, path: Path) -> bool:
    try:
        return path.resolve().is_relative_to(root.resolve())
    except OSError:
        return False
