"""Read a library file out of its Telegram parts.

The file is not one Telegram document: it is a sequence of documents, each
holding a contiguous byte range. This module turns those ranges back into one
logical stream, filling the sparse chunk cache on the way. It is the only place
that knows how a `LibraryFile` maps onto `LibraryPart` rows.
"""
from __future__ import annotations

import logging
from bisect import bisect_right
from typing import AsyncIterator

from sqlalchemy import select

from app.db.models import Library, LibraryFile, LibraryPart
from app.library.cache import ChunkCache, MessageCache, MissingPart
from app.library.runtime import library_runtime
from app.library.uploader import file_version

log = logging.getLogger(__name__)

# Sender.read_range asks Telegram for at most 512 KB per GetFile request.
READ_SLICE = 512 * 1024


def parts_of(file_row: LibraryFile) -> list[dict]:
    """Strictly parse the legacy JSON projection.

    The child table is the authority; this projection is only a compatibility
    fallback for rows with no child rows (and for callers without a DB).  A
    malformed entry must never silently become a zero-length or zero-message
    part.
    """
    rows = file_row.parts_json or []
    if not isinstance(rows, list):
        raise MissingPart("parts_json is not a list")
    parts: list[dict] = []
    for row in rows:
        if not isinstance(row, dict):
            raise MissingPart("parts_json contains a non-object entry")
        if "message_id" not in row:
            raise MissingPart("parts_json entry is missing message_id")
        if not row.get("message_id"):
            raise MissingPart("parts_json entry has an empty message_id")
        for key in ("idx", "offset", "length"):
            if key not in row:
                raise MissingPart(f"parts_json entry is missing {key}")
        try:
            idx = int(row["idx"])
            offset = int(row["offset"])
            length = int(row["length"])
            message_id = int(row["message_id"])
            channel_id = int(row.get("channel_id") or 0)
            document_id = int(row.get("document_id") or 0)
            document_size = int(row.get("document_size") or 0)
            remote_account_id = int(row.get("remote_account_id") or 0)
        except (TypeError, ValueError) as exc:
            raise MissingPart("parts_json contains an invalid integer") from exc
        parts.append(
            {
                "idx": idx,
                "offset": offset,
                "length": length,
                "message_id": message_id,
                "channel_id": channel_id,
                "document_id": document_id,
                "document_size": document_size,
                "remote_account_id": remote_account_id,
            }
        )
    parts.sort(key=lambda row: row["offset"])
    _validate_part_map(parts)
    return parts


def _validate_part_map(parts: list[dict]) -> None:
    """Reject ambiguous topologies before any byte is requested."""
    seen: set[int] = set()
    messages: set[tuple[int, int]] = set()
    for part in parts:
        if part["idx"] in seen:
            raise MissingPart(f"duplicate part index {part['idx']}")
        seen.add(part["idx"])
        if part["offset"] < 0 or part["length"] <= 0 or part["message_id"] <= 0:
            raise MissingPart(f"invalid part {part['idx']}: {part}")
        if part["document_id"] and part["document_size"] and part["document_size"] != part["length"]:
            raise MissingPart(f"part {part['idx']} document size does not match its range")
        identity = (int(part.get("channel_id") or 0), int(part["message_id"]))
        if identity in messages:
            raise MissingPart(
                f"duplicate message {part['message_id']} in channel {identity[0]}"
            )
        messages.add(identity)

def _segments(parts: list[dict], start: int, end: int) -> list[tuple[dict, int, int]]:
    """Map [start, end) onto parts, refusing gaps and overlaps.

    A short read must never be papered over by the next part's beginning: the
    bytes a caller receives have to sit at the offset it asked for. Every gap,
    overlap, duplicate index or missing message is an error, not a skip.
    """
    if start < 0 or end < start:
        raise MissingPart(f"invalid range {start}+{end - start}")
    if not parts:
        raise MissingPart("file has no uploaded parts")
    offsets = [part["offset"] for part in parts]
    index = bisect_right(offsets, start) - 1
    if index < 0:
        raise MissingPart(f"range starts at {start}, before the first part at {offsets[0]}")
    if index > 0:
        previous = parts[index - 1]
        if previous["offset"] + previous["length"] > parts[index]["offset"]:
            raise MissingPart(
                f"parts {previous['idx']} and {parts[index]['idx']} overlap at "
                f"{parts[index]['offset']}"
            )
    cursor = start
    out: list[tuple[dict, int, int]] = []
    while cursor < end:
        if index >= len(parts):
            raise MissingPart(f"range {start}+{end - start} is not covered by parts")
        part = parts[index]
        part_end = part["offset"] + part["length"]
        if out and part["offset"] != cursor:
            raise MissingPart(
                f"parts are not contiguous at {cursor}: part {part['idx']} starts at {part['offset']}"
            )
        if part["offset"] > cursor:
            raise MissingPart(f"gap at {cursor} before part {part['idx']}")
        if part_end <= cursor:
            raise MissingPart(f"part {part['idx']} ends at {part_end}, before {cursor}")
        local = cursor - part["offset"]
        take = min(part["length"] - local, end - cursor)
        out.append((part, local, take))
        cursor += take
        index += 1
    return out


async def load_parts(db, file_row: LibraryFile) -> list[dict]:
    """Return the authoritative part map.

    Child rows are the single source of truth whenever they exist.  The JSON
    projection is used only for legacy/synthetic rows that have no children,
    and even then it is parsed strictly.  This prevents a stale projection
    from hiding a replaced document identity or a changed layout.
    """
    if db is None:
        return parts_of(file_row)
    version_uuid = str(getattr(file_row, "version_uuid", "") or "")
    async with db.read() as session:
        parts = (
            await session.execute(
                select(LibraryPart)
                .where(
                    LibraryPart.file_id == file_row.id,
                    LibraryPart.version_uuid == version_uuid,
                )
                .order_by(LibraryPart.idx)
            )
        ).scalars().all()
        if not parts and version_uuid:
            parts = (
                await session.execute(
                    select(LibraryPart)
                    .where(
                        LibraryPart.file_id == file_row.id,
                        LibraryPart.version_uuid == "",
                    )
                    .order_by(LibraryPart.idx)
                )
            ).scalars().all()
    if not parts:
        return parts_of(file_row)
    out = []
    for part in parts:
        if not part.message_id:
            raise MissingPart(f"part {part.idx} has no message_id")
        out.append(
            {
                "idx": int(part.idx),
                "offset": int(part.offset),
                "length": int(part.length),
                "message_id": int(part.message_id or 0),
                "channel_id": int(part.channel_id or 0),
                "document_id": int(getattr(part, "document_id", 0) or 0),
                "document_size": int(getattr(part, "document_size", 0) or 0),
                "remote_account_id": int(getattr(part, "remote_account_id", 0) or 0),
            }
        )
    _validate_part_map(out)
    return out


class LibraryStreamer:
    def __init__(
        self,
        *,
        db,
        runtimes,
        cache: ChunkCache,
        messages: MessageCache,
        read_slice: int = READ_SLICE,
    ) -> None:
        self.db = db
        self.runtimes = runtimes
        self.cache = cache
        self.messages = messages
        self.read_slice = max(4 * 1024, int(read_slice))

    async def _resolve_read_identity(
        self, runtime, library: Library, parts: list[dict], version: str
    ) -> None:
        """Lock every part to the document identity observed for this read.

        Legacy rows carry no per-part document id.  Fetch one bounded metadata
        observation now, then use that real id for the whole read and for the
        cache namespace.  A later equal-length replacement therefore cannot
        be spliced into bytes already returned for the old document.
        """
        for part in parts:
            remote_account = int(part.get("remote_account_id") or 0)
            if remote_account and remote_account != int(library.account_id or 0):
                raise MissingPart(
                    f"part {part['idx']} belongs to another account"
                )
            effective_channel = int(
                part.get("channel_id") or getattr(library, "channel_id", 0) or 0
            )
            if part.get("document_id"):
                continue
            message = await self.messages.get(
                runtime,
                library,
                int(part["message_id"]),
                version=version,
                channel_id=effective_channel,
                document_id="",
                document_size=int(part["length"]),
                force=True,
            )
            document = getattr(message, "document", None)
            document_id = str(getattr(document, "id", "") or "")
            if not document_id:
                raise MissingPart(
                    f"message {part['message_id']} has no document identity"
                )
            part["document_id"] = document_id
            if not part.get("document_size"):
                part["document_size"] = int(part["length"])

    async def iter_range(
        self,
        library: Library,
        file_row: LibraryFile,
        start: int,
        length: int,
    ) -> AsyncIterator[bytes]:
        if length <= 0:
            return
        runtime = library_runtime(self.runtimes, library.account_id)
        if runtime is None or runtime.client is None:
            raise MissingPart("account is not connected")
        parts = await load_parts(self.db, file_row)
        version = file_version(int(file_row.size), int(getattr(file_row, "mtime_ns", 0) or 0))
        await self._resolve_read_identity(runtime, library, parts, version)
        end = start + length
        for part, local_start, take in _segments(parts, start, end):
            async for chunk in self._iter_part(
                runtime, library, file_row, part, local_start, local_start + take,
                single_part=len(parts) == 1,
            ):
                yield chunk

    async def _iter_part(
        self,
        runtime,
        library: Library,
        file_row: LibraryFile,
        part: dict,
        local_start: int,
        local_end: int,
        *,
        single_part: bool = False,
    ) -> AsyncIterator[bytes]:
        chunk_size = self.cache.chunk_bytes
        version = file_version(int(file_row.size), int(getattr(file_row, "mtime_ns", 0) or 0))
        # A file-level tg_file_id only represents a single-part document.  For
        # a split file use a per-part id when the manifest captured one; never
        # apply part 0's document id to every part.
        document_id = str(part.get("document_id") or "")
        if not document_id and single_part:
            document_id = str(getattr(file_row, "tg_file_id", "") or "")
        effective_channel = int(
            part.get("channel_id") or getattr(library, "channel_id", 0) or 0
        )
        access_hash = int(getattr(library, "channel_access_hash", 0) or 0)
        pos = local_start
        while pos < local_end:
            chunk_idx = pos // chunk_size
            chunk_start = chunk_idx * chunk_size
            block_len = min(chunk_size, part["length"] - chunk_start)
            if block_len <= 0:
                break
            block = await self.cache.get(
                library_id=library.id,
                sha256=file_row.sha256 or "",
                part_idx=int(part["idx"]),
                chunk_idx=int(chunk_idx),
                loader=lambda chunk_start=chunk_start, block_len=block_len: self._load_block(
                    runtime,
                    library,
                    part["message_id"],
                    chunk_start,
                    block_len,
                    version=version,
                    channel_id=effective_channel,
                    document_id=document_id,
                    part_length=int(part["length"]),
                ),
                expected=block_len,
                version=version,
                message_id=int(part["message_id"]),
                channel_id=effective_channel,
                document_id=document_id,
                offset=int(part["offset"]),
                part_length=int(part["length"]),
                account_id=int(getattr(library, "account_id", 0) or 0),
                channel_access_hash=access_hash,
            )
            take_from = max(0, pos - chunk_start)
            take_to = min(len(block), local_end - chunk_start)
            if take_to <= take_from:
                raise MissingPart(
                    f"short chunk at part {part['idx']} offset {chunk_start}: "
                    f"{len(block)} of {block_len} bytes"
                )
            yield block[take_from:take_to]
            pos = chunk_start + take_to

    async def _load_block(
        self,
        runtime,
        library: Library,
        message_id: int,
        offset: int,
        length: int,
        *,
        version: str,
        channel_id: int,
        document_id: str,
        part_length: int,
    ) -> bytes:
        message = await self.messages.get(
            runtime,
            library,
            message_id,
            version=version,
            channel_id=channel_id,
            document_id=document_id,
            document_size=part_length,
        )
        sender = runtime.sender
        if sender is None:
            raise MissingPart("account has no sender")
        out = bytearray()
        cursor = offset
        remaining = length
        while remaining > 0:
            want = min(self.read_slice, remaining)
            data = await sender.read_range(message, cursor, want)
            if not data:
                raise MissingPart(f"Telegram returned no data at {cursor} of message {message_id}")
            if len(data) > want:
                data = data[:want]
            out.extend(data)
            cursor += len(data)
            remaining -= len(data)
        return bytes(out)

    async def read_exact(
        self,
        library: Library,
        file_row: LibraryFile,
        offset: int,
        length: int,
        *,
        force: bool = False,
        parts: list[dict] | None = None,
    ) -> bytes:
        """Direct read used by verification; bypasses the disk cache on purpose."""
        runtime = library_runtime(self.runtimes, library.account_id)
        if runtime is None or runtime.client is None:
            raise MissingPart("account is not connected")
        version = file_version(int(file_row.size), int(getattr(file_row, "mtime_ns", 0) or 0))
        if parts is None:
            parts = await load_parts(self.db, file_row)
        await self._resolve_read_identity(runtime, library, parts, version)
        out = bytearray()
        for part, local, want in _segments(parts, offset, offset + length):
            effective_channel = int(
                part.get("channel_id") or getattr(library, "channel_id", 0) or 0
            )
            message = await self.messages.get(
                runtime,
                library,
                part["message_id"],
                version=version,
                channel_id=effective_channel,
                document_id=(
                    str(part.get("document_id") or "")
                    if part.get("document_id")
                    else (
                        str(getattr(file_row, "tg_file_id", "") or "")
                        if len(parts) == 1
                        else ""
                    )
                ),
                document_size=int(part["length"]),
                force=force,
            )
            sender = runtime.sender
            if sender is None:
                raise MissingPart("account has no sender")
            got = 0
            while got < want:
                slice_len = min(self.read_slice, want - got)
                data = await sender.read_range(message, local + got, slice_len)
                if not data:
                    raise MissingPart(f"short read at {offset + len(out) + got}")
                if len(data) > slice_len:
                    data = data[:slice_len]
                out.extend(data)
                got += len(data)
        return bytes(out)

    async def hash_range(
        self,
        library: Library,
        file_row: LibraryFile,
        offset: int,
        length: int,
        *,
        block: int = 4 * 1024 * 1024,
        force: bool = False,
        parts: list[dict] | None = None,
    ) -> str:
        """SHA-256 of a remote range without holding the whole range in memory."""
        import hashlib

        runtime = library_runtime(self.runtimes, library.account_id)
        if runtime is None or runtime.client is None:
            raise MissingPart("account is not connected")
        version = file_version(int(file_row.size), int(getattr(file_row, "mtime_ns", 0) or 0))
        if parts is None:
            parts = await load_parts(self.db, file_row)
            await self._resolve_read_identity(runtime, library, parts, version)
        digest = hashlib.sha256()
        cursor = offset
        remaining = length
        while remaining > 0:
            want = min(block, remaining)
            digest.update(
                await self.read_exact(
                    library, file_row, cursor, want, force=force, parts=parts
                )
            )
            cursor += want
            remaining -= want
        return digest.hexdigest()
