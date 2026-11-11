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

log = logging.getLogger(__name__)

# Sender.read_range asks Telegram for at most 512 KB per GetFile request.
READ_SLICE = 512 * 1024


def parts_of(file_row: LibraryFile) -> list[dict]:
    rows = file_row.parts_json or []
    return sorted(
        (
            {
                "idx": int(row.get("idx", 0)),
                "offset": int(row.get("offset", 0)),
                "length": int(row.get("length", 0)),
                "message_id": int(row.get("message_id") or 0),
            }
            for row in rows
            if row.get("message_id")
        ),
        key=lambda row: row["offset"],
    )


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
        if not parts:
            raise MissingPart("file has no uploaded parts")
        offsets = [part["offset"] for part in parts]
        end = start + length
        index = max(0, bisect_right(offsets, start) - 1)
        while index < len(parts) and start < end:
            part = parts[index]
            part_end = part["offset"] + part["length"]
            if part_end <= start:
                index += 1
                continue
            local_start = max(0, start - part["offset"])
            local_end = min(part["length"], end - part["offset"])
            async for chunk in self._iter_part(runtime, library, file_row, part, local_start, local_end):
                yield chunk
            start = part["offset"] + local_end
            index += 1
        if start < end:
            raise MissingPart(f"range {start}+{end - start} is not covered by parts")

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
        pos = local_start
        while pos < local_end:
            chunk_idx = pos // chunk_size
            chunk_start = chunk_idx * chunk_size
            block_len = min(chunk_size, part["length"] - chunk_start)
            if block_len <= 0:
                break
            block = await self.cache.get(
                library_id=library.id,
                sha256=file_row.sha256 or f"file{file_row.id}",
                part_idx=int(part["idx"]),
                chunk_idx=int(chunk_idx),
                loader=lambda chunk_start=chunk_start, block_len=block_len: self._load_block(
                    runtime, library, part["message_id"], chunk_start, block_len
                ),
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

    async def _load_block(self, runtime, library: Library, message_id: int, offset: int, length: int) -> bytes:
        message = await self.messages.get(runtime, library, message_id)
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
        offsets = [part["offset"] for part in parts]
        index = max(0, bisect_right(offsets, offset) - 1)
        out = bytearray()
        cursor = offset
        remaining = length
        while remaining > 0 and index < len(parts):
            part = parts[index]
            part_end = part["offset"] + part["length"]
            if part_end <= cursor:
                index += 1
                continue
            local = cursor - part["offset"]
            want = min(remaining, part["length"] - local)
            message = await self.messages.get(runtime, library, part["message_id"])
            sender = runtime.sender
            got = 0
            while got < want:
                slice_len = min(self.read_slice, want - got)
                data = await sender.read_range(message, local + got, slice_len)
                if not data:
                    raise MissingPart(f"short read at {cursor + got}")
                out.extend(data)
                got += len(data)
            cursor += want
            remaining -= want
            index += 1
        if remaining:
            raise MissingPart(f"range {offset}+{length} is not covered by parts")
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
