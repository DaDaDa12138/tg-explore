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
    rows = file_row.parts_json or []
    parts = sorted(
        (
            {
                "idx": int(row.get("idx", 0)),
                "offset": int(row.get("offset", 0)),
                "length": int(row.get("length", 0)),
                "message_id": int(row.get("message_id") or 0),
                "channel_id": int(row.get("channel_id") or 0),
                "document_id": str(row.get("document_id") or ""),
            }
            for row in rows
            if row.get("message_id")
        ),
        key=lambda row: row["offset"],
    )
    seen: set[int] = set()
    for part in parts:
        if part["idx"] in seen:
            raise MissingPart(f"duplicate part index {part['idx']}")
        seen.add(part["idx"])
        if part["offset"] < 0 or part["length"] <= 0 or part["message_id"] <= 0:
            raise MissingPart(f"invalid part {part['idx']}: {part}")
    return parts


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
    rows = parts_of(file_row)
    if rows:
        return rows
    async with db.read() as session:
        parts = (
            await session.execute(
                select(LibraryPart)
                .where(LibraryPart.file_id == file_row.id, LibraryPart.message_id.is_not(None))
                .order_by(LibraryPart.idx)
            )
        ).scalars().all()
    return [
        {
            "idx": part.idx,
            "offset": int(part.offset),
            "length": int(part.length),
            "message_id": int(part.message_id or 0),
            "channel_id": int(part.channel_id or 0),
        }
        for part in parts
    ]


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
        end = start + length
        for part, local_start, take in _segments(parts, start, end):
            async for chunk in self._iter_part(
                runtime, library, file_row, part, local_start, local_start + take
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
    ) -> AsyncIterator[bytes]:
        chunk_size = self.cache.chunk_bytes
        version = file_version(int(file_row.size), int(getattr(file_row, "mtime_ns", 0) or 0))
        # A file-level tg_file_id only represents a single-part document.  For
        # a split file use a per-part id when the manifest captured one; never
        # apply part 0's document id to every part.
        document_id = str(part.get("document_id") or "")
        if not document_id and len(getattr(file_row, "parts_json", None) or []) == 1:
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
    ) -> bytes:
        """Direct read used by verification; bypasses the disk cache on purpose."""
        runtime = library_runtime(self.runtimes, library.account_id)
        if runtime is None or runtime.client is None:
            raise MissingPart("account is not connected")
        parts = await load_parts(self.db, file_row)
        version = file_version(int(file_row.size), int(getattr(file_row, "mtime_ns", 0) or 0))
        all_parts = parts_of(file_row)
        out = bytearray()
        for part, local, want in _segments(parts, offset, offset + length):
            message = await self.messages.get(
                runtime,
                library,
                part["message_id"],
                version=version,
                channel_id=int(part.get("channel_id") or 0),
                document_id=(
                    str(part.get("document_id") or "")
                    if part.get("document_id")
                    else (
                        str(getattr(file_row, "tg_file_id", "") or "")
                        if len(all_parts) == 1
                        else ""
                    )
                ),
                document_size=int(part["length"]),
                force=True,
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
    ) -> str:
        """SHA-256 of a remote range without holding the whole range in memory."""
        import hashlib

        digest = hashlib.sha256()
        cursor = offset
        remaining = length
        while remaining > 0:
            want = min(block, remaining)
            digest.update(await self.read_exact(library, file_row, cursor, want))
            cursor += want
            remaining -= want
        return digest.hexdigest()
