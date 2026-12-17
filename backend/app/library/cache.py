"""Sparse chunk cache and Telegram message cache for the read path.

A media player seeks. Re-downloading a 40 GB remux from Telegram every time the
user drags the progress bar is both slow and expensive, so a read is split into
fixed chunks that are cached on disk. Only the chunks actually touched are
fetched; a hit is served from the local disk without a single Telegram request.

The cache is deliberately disposable: a missing file is a miss, not an error.
The database and Telegram remain the source of truth.
"""
from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import shutil
import time
from collections import OrderedDict
from pathlib import Path

from telethon import errors
from telethon.tl import types

log = logging.getLogger(__name__)

MIN_FREE_BYTES = 1024 * 1024 * 1024
# Eviction scans the whole cache tree.  Doing that every 32 writes made a
# busy library pay a directory walk several times per second; keep the
# amortised check bounded while still enforcing the cap shortly after growth.
EVICT_INTERVAL = 256
_SHA_RE = re.compile(r"^[0-9a-fA-F]{64}$")


class MissingPart(RuntimeError):
    """The Telegram message that holds a part no longer exists."""


class ChunkCache:
    def __init__(
        self,
        root: Path,
        *,
        max_bytes: int,
        chunk_bytes: int,
        min_free_bytes: int = MIN_FREE_BYTES,
        guard_reserve_bytes: int = 0,
    ) -> None:
        self.root = root
        self.max_bytes = max(0, int(max_bytes))
        self.chunk_bytes = max(64 * 1024, int(chunk_bytes))
        # The media-capacity guard reserves space on the same filesystem.  A
        # cache floor lower than that reservation would make eviction and the
        # guard fight over the last free bytes, so honour the larger floor.
        self.min_free_bytes = max(0, int(min_free_bytes), int(guard_reserve_bytes or 0))
        self.hits = 0
        self.misses = 0
        self.evictions = 0
        self.bypasses = 0
        self._inflight: dict[str, asyncio.Future[bytes]] = {}
        self._lock = asyncio.Lock()
        self._writes = 0

    def path_for(
        self,
        library_id: int,
        sha256: str,
        part_idx: int,
        chunk_idx: int,
        *,
        version: str = "",
        message_id: int = 0,
        channel_id: int = 0,
        document_id: str = "",
        offset: int = 0,
        part_length: int = 0,
    ) -> Path:
        """Content-addressed cache path.

        A library file's hash can be absent (large files, legacy rows).  In
        that case the file version (size/mtime), peer/message/document and
        part layout are part of the namespace: a changed file can never hit
        a chunk written for its predecessor, even when both share a path and
        size.  ``chunk_bytes`` is included because a different chunking
        changes what every index means.
        """
        digest = sha256 or "unknown"
        if not _SHA_RE.match(digest):
            digest = "nohash"
        if not sha256 and not version:
            raise ValueError("cache key needs a content hash or a file version")
        identity = "\0".join(
            [
                str(library_id),
                str(version),
                str(int(message_id)),
                str(int(channel_id)),
                str(document_id or ""),
                str(int(offset)),
                str(int(part_length)),
                str(int(part_idx)),
                str(int(chunk_idx)),
                str(int(self.chunk_bytes)),
            ]
        )
        namespace = hashlib.sha256(identity.encode("utf-8")).hexdigest()[:32]
        return (
            self.root
            / str(library_id)
            / digest[:2]
            / digest
            / namespace
            / f"{chunk_idx}.bin"
        )

    async def get(
        self,
        *,
        library_id: int,
        sha256: str,
        part_idx: int,
        chunk_idx: int,
        loader,
        expected: int | None = None,
        version: str = "",
        message_id: int = 0,
        channel_id: int = 0,
        document_id: str = "",
        offset: int = 0,
        part_length: int = 0,
    ) -> bytes:
        if self.max_bytes <= 0:
            self.bypasses += 1
            return self._checked(await loader(), expected)
        path = self.path_for(
            library_id,
            sha256,
            part_idx,
            chunk_idx,
            version=version,
            message_id=message_id,
            channel_id=channel_id,
            document_id=document_id,
            offset=offset,
            part_length=part_length,
        )
        if path.exists():
            try:
                data = await asyncio.to_thread(path.read_bytes)
                # A chunk left by an older version, a crashed write or a
                # changed chunk size is not a hit: serving it short would end
                # the HTTP body before its declared Content-Length.
                if expected is not None and len(data) != expected:
                    await asyncio.to_thread(path.unlink)
                else:
                    await asyncio.to_thread(os.utime, path, None)
                    self.hits += 1
                    return data
            except OSError:
                pass
        if self._disk_is_low():
            # A cache that fills the disk takes the database down with it. Drop
            # disposable chunks first; a read from Telegram is slower, not fatal.
            await asyncio.to_thread(self.evict_until_free)
            self.bypasses += 1
            return self._checked(await loader(), expected)
        key = str(path)
        async with self._lock:
            future = self._inflight.get(key)
            owner = future is None
            if owner:
                future = asyncio.get_running_loop().create_future()
                self._inflight[key] = future
        if not owner:
            try:
                return await asyncio.shield(future)
            except asyncio.CancelledError:
                current = asyncio.current_task()
                if current is not None and current.cancelling():
                    raise
                # The owner was cancelled, not this caller.  Retry once so a
                # second reader is not punished for the first reader leaving.
                return await self.get(
                    library_id=library_id,
                    sha256=sha256,
                    part_idx=part_idx,
                    chunk_idx=chunk_idx,
                    loader=loader,
                    expected=expected,
                    version=version,
                    message_id=message_id,
                    channel_id=channel_id,
                    document_id=document_id,
                    offset=offset,
                    part_length=part_length,
                )
        try:
            data = self._checked(await loader(), expected)
            try:
                await asyncio.to_thread(self._store, path, data)
            except OSError as exc:
                # A full/read-only cache is disposable: serve this read from
                # memory and let the next request retry the cache.
                self.bypasses += 1
                log.warning("library cache write failed for %s: %s", path, exc)
            self.misses += 1
            self._writes += 1
            future.set_result(data)
            if self._writes % EVICT_INTERVAL == 0:
                await asyncio.to_thread(self.evict)
            return data
        except asyncio.CancelledError:
            future.cancel()
            raise
        except BaseException as exc:
            if not future.done():
                future.set_exception(exc)
            raise
        finally:
            async with self._lock:
                self._inflight.pop(key, None)

    @staticmethod
    def _checked(data: bytes, expected: int | None) -> bytes:
        if not isinstance(data, (bytes, bytearray)):
            raise MissingPart("cache loader returned non-bytes data")
        data = bytes(data)
        if expected is not None and len(data) != expected:
            raise MissingPart(
                f"cache loader returned {len(data)} bytes, expected {expected}"
            )
        return data

    def _disk_is_low(self) -> bool:
        try:
            usage = os.statvfs(self.root)
        except OSError:
            return False
        return usage.f_bavail * usage.f_frsize < self.min_free_bytes

    @staticmethod
    def _store(path: Path, data: bytes) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_name(f".{path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp")
        try:
            temp.write_bytes(data)
            os.replace(temp, path)
        finally:
            try:
                temp.unlink()
            except OSError:
                pass

    def _files(self) -> list[tuple[int, int, Path]]:
        rows: list[tuple[int, int, Path]] = []
        if not self.root.exists():
            return rows
        for directory, _dirs, names in os.walk(self.root):
            for name in names:
                path = Path(directory) / name
                try:
                    stat = path.stat()
                except OSError:
                    continue
                rows.append((stat.st_mtime_ns, stat.st_size, path))
        return rows

    def evict_until_free(self) -> int:
        """Drop oldest chunks until the disk is above the configured floor."""
        if self.min_free_bytes <= 0 or not self.root.exists():
            return 0
        try:
            usage = shutil.disk_usage(self.root)
        except OSError:
            return 0
        target = self.min_free_bytes + 512 * 1024 * 1024
        if usage.free >= target:
            return 0
        removed = 0
        for _mtime, _size, path in sorted(self._files()):
            try:
                path.unlink()
                removed += 1
            except OSError:
                continue
            if removed % 32 == 0:
                try:
                    if shutil.disk_usage(self.root).free >= target:
                        break
                except OSError:
                    break
        if removed:
            self.evictions += removed
            log.info("library cache pressure evicted %d chunks", removed)
        return removed

    def evict(self) -> int:
        """Drop least-recently-used chunks until the cache is back under 90 %."""
        if self.max_bytes <= 0:
            return 0
        rows = self._files()
        total = sum(size for _mtime, size, _path in rows)
        if total <= self.max_bytes:
            return 0
        target = int(self.max_bytes * 0.9)
        removed = 0
        for _mtime, size, path in sorted(rows):
            if total <= target:
                break
            try:
                path.unlink()
                total -= size
                removed += 1
            except OSError:
                continue
        if removed:
            self.evictions += removed
            log.info("library cache evicted %d chunks (%s bytes left)", removed, total)
        return removed

    def stats(self) -> dict:
        rows = self._files()
        return {
            "chunk_bytes": self.chunk_bytes,
            "max_bytes": self.max_bytes,
            "bytes": sum(size for _mtime, size, _path in rows),
            "chunks": len(rows),
            "hits": self.hits,
            "misses": self.misses,
            "evictions": self.evictions,
            "bypasses": self.bypasses,
        }


class MessageCache:
    """Small LRU of Telegram messages, so a seek does not refetch metadata.

    A message id is only unique inside one account/channel.  Caching by
    ``(library, message_id)`` alone let a changed channel, a replaced document
    or a rotated access hash reuse metadata (and file_reference) from another
    permission domain.  The key therefore carries the account, channel,
    access hash, document identity and file version; a mismatch is a miss.
    """

    def __init__(self, capacity: int = 512) -> None:
        self.capacity = max(8, int(capacity))
        self._rows: OrderedDict[tuple, types.Message] = OrderedDict()

    def _peer(self, library) -> types.InputPeerChannel:
        return types.InputPeerChannel(int(library.channel_id), int(library.channel_access_hash or 0))

    @staticmethod
    def _document(message) -> object:
        return getattr(message, "document", None)

    def _key(
        self,
        library,
        message_id: int,
        *,
        version: str,
        channel_id: int,
        document_id: str,
        document_size: int,
    ) -> tuple:
        return (
            int(library.id),
            int(getattr(library, "account_id", 0) or 0),
            int(library.channel_id or 0),
            int(library.channel_access_hash or 0),
            int(message_id),
            str(version or ""),
            int(channel_id or 0),
            str(document_id or ""),
            int(document_size or 0),
        )

    async def get(
        self,
        runtime,
        library,
        message_id: int,
        *,
        version: str = "",
        channel_id: int = 0,
        document_id: str = "",
        document_size: int = 0,
        force: bool = False,
    ) -> types.Message:
        key = self._key(
            library,
            message_id,
            version=version,
            channel_id=channel_id,
            document_id=document_id,
            document_size=document_size,
        )
        cached = None if force else self._rows.get(key)
        if cached is not None:
            document = self._document(cached)
            if (
                document is not None
                and (not document_id or str(getattr(document, "id", "")) == str(document_id))
                and (not document_size or int(getattr(document, "size", 0) or 0) == int(document_size))
            ):
                self._rows.move_to_end(key)
                return cached
            self._rows.pop(key, None)
        client = runtime.client
        if client is None:
            raise MissingPart("account is not connected")
        peer = self._peer(library)
        try:
            message = await client.get_messages(peer, ids=int(message_id))
        except (errors.ChannelInvalidError, errors.ChannelPrivateError, ValueError):
            # The stored access hash may belong to a previous session or a channel
            # that was migrated; one entity lookup is cheaper than failing a stream.
            entity = await client.get_entity(types.PeerChannel(int(library.channel_id)))
            library.channel_access_hash = int(getattr(entity, "access_hash", 0) or 0)
            message = await client.get_messages(self._peer(library), ids=int(message_id))
        if message is None or getattr(message, "document", None) is None:
            raise MissingPart(f"message {message_id} has no document")
        document = message.document
        if document_id and str(getattr(document, "id", "")) != str(document_id):
            raise MissingPart(f"message {message_id} no longer holds the expected document")
        if document_size and int(getattr(document, "size", 0) or 0) != int(document_size):
            raise MissingPart(f"message {message_id} document size changed")
        if channel_id and int(getattr(message, "chat_id", 0) or 0) not in {0, int(channel_id)}:
            raise MissingPart(f"message {message_id} belongs to another channel")
        self._rows[key] = message
        while len(self._rows) > self.capacity:
            self._rows.popitem(last=False)
        return message
