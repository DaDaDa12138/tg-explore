"""Shared source resolution and immutable-layout identity for verification."""
from __future__ import annotations

import asyncio
import hashlib
import stat
from pathlib import Path

from app.db.models import Library, LibraryFile, LibraryPart, LibraryWatchSource
from app.library import uploader
from app.telegram.peers import canonical_channel_id


class VerificationError(RuntimeError):
    """A verification precondition failed; the message is safe to classify."""


def layout_hash(
    file_id: int,
    version: str,
    account_id: int,
    channel_id: int,
    parts: list[LibraryPart],
) -> str:
    rows = sorted(parts, key=lambda part: int(part.idx))
    material = "\n".join(
        [
            f"file={int(file_id)}",
            f"version={version}",
            f"account={int(account_id)}",
            f"channel={int(channel_id)}",
            *[
                f"{int(part.idx)}:{int(part.offset)}:{int(part.length)}:"
                f"{int(part.message_id or 0)}:{int(part.channel_id or 0)}"
                for part in rows
            ],
        ]
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()


def check_layout(
    file_row: LibraryFile,
    parts: list[LibraryPart],
    library: Library,
) -> None:
    """Reject gaps, overlap, duplicate remote messages and stale JSON views.

    O(n) in the number of parts.  The digest is computed from the child table
    (the source used by reads), and the cached JSON is required to agree with
    it rather than silently becoming a second truth.
    """
    if not parts:
        raise VerificationError("file has no uploaded parts")
    expected_size = int(file_row.size or 0)
    cursor = 0
    seen_messages: set[tuple[int, int]] = set()
    expected_channel = canonical_channel_id(int(library.channel_id or 0))
    for index, part in enumerate(sorted(parts, key=lambda item: int(item.idx))):
        if int(part.idx) != index:
            raise VerificationError(f"part index gap: expected {index}, got {part.idx}")
        if int(part.offset) != cursor:
            raise VerificationError(f"part {part.idx} offset does not continue the previous range")
        if int(part.length) <= 0:
            raise VerificationError(f"part {part.idx} has a non-positive length")
        message_id = int(part.message_id or 0)
        if message_id <= 0:
            raise VerificationError(f"part {part.idx} has no Telegram message")
        part_channel = canonical_channel_id(int(part.channel_id or 0))
        if part_channel and expected_channel and part_channel != expected_channel:
            raise VerificationError(f"part {part.idx} belongs to another channel")
        # A legacy channel=0 is unknown, never silently claimed.  Use the
        # library channel only to detect a duplicate (channel, message) pair.
        key = (part_channel or expected_channel or 0, message_id)
        if key in seen_messages:
            raise VerificationError(f"part {part.idx} reuses a remote message")
        seen_messages.add(key)
        cursor += int(part.length)
    if cursor != expected_size:
        raise VerificationError(f"part sizes add up to {cursor}, expected {expected_size}")
    if int(file_row.part_count or 0) not in (0, len(parts)):
        raise VerificationError("part_count does not match the part table")
    cached = file_row.parts_json
    if cached is not None:
        if not isinstance(cached, list) or len(cached) != len(parts):
            raise VerificationError("parts_json does not match the part table")
        ordered = sorted(parts, key=lambda item: int(item.idx))
        for raw, part in zip(cached, ordered, strict=False):
            if not isinstance(raw, dict):
                raise VerificationError("parts_json contains a non-object entry")
            expected = {
                "idx": int(part.idx),
                "offset": int(part.offset),
                "length": int(part.length),
                "message_id": int(part.message_id or 0),
                "channel_id": int(part.channel_id or 0),
            }
            for key_name, value in expected.items():
                if key_name in raw and int(raw.get(key_name) or 0) != value:
                    raise VerificationError(f"parts_json disagrees on {key_name} for part {part.idx}")


async def resolve_source(
    session,
    library: Library,
    row: LibraryFile,
    settings,
    *,
    root_override: Path | None = None,
) -> Path | None:
    """Resolve the one local source a content check is allowed to read.

    Watch-source rows use their external source_path and source root; ordinary
    rows use the library root.  Escapes, symlinks outside the root, deleted
    sources and non-regular files are unavailable.  Metadata checks still work
    without calling this helper.
    """
    if row.deleted_at is not None or row.source_deleted_at is not None:
        return None
    if row.watch_source_id is not None:
        source = await session.get(LibraryWatchSource, int(row.watch_source_id))
        if source is None or int(source.library_id) != int(library.id):
            return None
        if not row.source_path:
            return None
        try:
            root = await asyncio.to_thread(Path(source.path).expanduser().resolve)
            path = await asyncio.to_thread(Path(row.source_path).expanduser().resolve)
        except OSError:
            return None
    else:
        if root_override is not None:
            root = root_override
        elif library.root:
            root = Path(library.root)
        elif getattr(settings, "library_roots", None):
            root = Path(settings.library_roots[0])
        else:
            return None
        try:
            root = await asyncio.to_thread(root.expanduser().resolve)
            path = await asyncio.to_thread((root / row.rel_path).expanduser().resolve)
        except OSError:
            return None
    try:
        if not uploader.ensure_under_root(root, path):
            return None
        st = await asyncio.to_thread(path.stat)
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode):
        return None
    return path
