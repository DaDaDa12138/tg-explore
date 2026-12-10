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
import logging
import os
import shutil
import time
from collections import OrderedDict
from pathlib import Path

from telethon import errors
from telethon.tl import types

log = logging.getLogger(__name__)

MIN_FREE_BYTES = 1024 * 1024 * 1024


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
    ) -> None:
        self.root = root
        self.max_bytes = max(0, int(max_bytes))
        self.chunk_bytes = max(64 * 1024, int(chunk_bytes))
        self.min_free_bytes = max(0, int(min_free_bytes))
        self.hits = 0
        self.misses = 0
        self.evictions = 0
        self.bypasses = 0
        self._inflight: dict[str, asyncio.Future[bytes]] = {}
        self._lock = asyncio.Lock()
        self._writes = 0

    def path_for(self, library_id: int, sha256: str, part_idx: int, chunk_idx: int) -> Path:
        digest = sha256 or "unknown"
        return (
            self.root
            / str(library_id)
            / digest[:2]
            / digest
            / str(part_idx)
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
    ) -> bytes:
        path = self.path_for(library_id, sha256, part_idx, chunk_idx)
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
            return await loader()
        key = str(path)
        async with self._lock:
            future = self._inflight.get(key)
            owner = future is None
            if owner:
                future = asyncio.get_running_loop().create_future()
                self._inflight[key] = future
        if not owner:
            return await asyncio.shield(future)
        try:
            data = await loader()
            await asyncio.to_thread(self._store, path, data)
            self.misses += 1
            self._writes += 1
            future.set_result(data)
            if self._writes % 32 == 0:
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
    """Small LRU of Telegram messages, so a seek does not refetch metadata."""

    def __init__(self, capacity: int = 512) -> None:
        self.capacity = max(8, int(capacity))
        self._rows: OrderedDict[tuple[int, int], types.Message] = OrderedDict()

    def _peer(self, library) -> types.InputPeerChannel:
        return types.InputPeerChannel(int(library.channel_id), int(library.channel_access_hash or 0))

    async def get(self, runtime, library, message_id: int) -> types.Message:
        key = (int(library.id), int(message_id))
        cached = self._rows.get(key)
        if cached is not None:
            self._rows.move_to_end(key)
            return cached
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
        self._rows[key] = message
        while len(self._rows) > self.capacity:
            self._rows.popitem(last=False)
        return message
