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

from app.telegram.peers import canonical_channel_id, message_matches_channel

log = logging.getLogger(__name__)

MIN_FREE_BYTES = 1024 * 1024 * 1024
# Eviction scans the whole cache tree.  Doing that every 32 writes made a
# busy library pay a directory walk several times per second; keep the
# amortised check bounded while still enforcing the cap shortly after growth.
EVICT_INTERVAL = 256
_SHA_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_CHUNK_RE = re.compile(r"^\d+\.bin$")
_NAMESPACE_RE = re.compile(r"^[0-9a-f]{32}$")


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
        self.soft_bytes = (
            min(self.max_bytes, max(self.chunk_bytes, self.max_bytes * 9 // 10))
            if self.max_bytes > 0
            else 0
        )
        self.hits = 0
        self.misses = 0
        self.evictions = 0
        self.bypasses = 0
        self._inflight: dict[str, asyncio.Future[bytes]] = {}
        self._lock = asyncio.Lock()
        self._budget_lock = asyncio.Lock()
        self._writes = 0
        self._usage_bytes: int | None = None
        self._index: dict[Path, tuple[int, int]] | None = None
        self._root_ready = False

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
        account_id: int = 0,
        channel_access_hash: int = 0,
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
                str(int(account_id or 0)),
                str(int(channel_access_hash or 0)),
                # chunk_idx is the file name below; keeping it out of the
                # namespace avoids one directory per chunk.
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
        account_id: int = 0,
        channel_access_hash: int = 0,
        observer=None,
    ) -> bytes:
        if self.max_bytes <= 0:
            self.bypasses += 1
            if observer is not None:
                observer.cache_bypass()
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
            account_id=account_id,
            channel_access_hash=channel_access_hash,
        )
        if path.exists() or path.is_symlink():
            # Never read a symlink, a foreign file or a malformed namespace,
            # even if its name happens to equal our deterministic cache path.
            if self._valid_cache_path(path):
                try:
                    data = await asyncio.to_thread(path.read_bytes)
                    # A chunk left by an older version, a crashed write or a
                    # changed chunk size is not a hit: serving it short would end
                    # the HTTP body before its declared Content-Length.
                    if expected is not None and len(data) != expected:
                        await asyncio.to_thread(path.unlink)
                    else:
                        await asyncio.to_thread(os.utime, path, None)
                        if self._index is not None:
                            self._index[path] = (time.time_ns(), len(data))
                        self.hits += 1
                        if observer is not None:
                            observer.cache_hit()
                        return data
                except OSError:
                    pass
        if not self.root.exists():
            try:
                await asyncio.to_thread(self.root.mkdir, parents=True, exist_ok=True)
                self._root_ready = True
            except OSError:
                pass
        if self._disk_is_low(int(expected or 0)):
            # A cache that fills the disk takes the database down with it. Drop
            # disposable chunks first; a read from Telegram is slower, not fatal.
            async with self._budget_lock:
                await asyncio.to_thread(self.evict_until_free)
            self.bypasses += 1
            if observer is not None:
                observer.cache_bypass()
            return self._checked(await loader(), expected)
        key = str(path)
        async with self._lock:
            future = self._inflight.get(key)
            owner = future is None
            if owner:
                future = asyncio.get_running_loop().create_future()
                self._inflight[key] = future
        if not owner:
            if observer is not None:
                observer.cache_coalesced()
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
                    account_id=account_id,
                    channel_access_hash=channel_access_hash,
                    observer=observer,
                )
        try:
            data = self._checked(await loader(), expected)
            try:
                async with self._budget_lock:
                    if not await asyncio.to_thread(self._install_budget, len(data)):
                        self.bypasses += 1
                        if observer is not None:
                            observer.cache_bypass()
                        future.set_result(data)
                        self.misses += 1
                        if observer is not None:
                            observer.cache_miss()
                        return data
                    old_size = 0
                    if self._index is not None:
                        old = self._index.get(path)
                        old_size = int(old[1]) if old is not None else 0
                    await asyncio.to_thread(self._store, path, data)
                    if self._usage_bytes is not None:
                        self._usage_bytes += len(data) - old_size
                    if self._index is not None:
                        self._index[path] = (time.time_ns(), len(data))
                    self.misses += 1
                    if observer is not None:
                        observer.cache_miss()
                    self._writes += 1
                    if self._usage_bytes is not None and self._usage_bytes > self.soft_bytes:
                        await asyncio.to_thread(self.evict)
            except OSError as exc:
                # A full/read-only cache is disposable: serve this read from
                # memory and let the next request retry the cache.
                self.bypasses += 1
                log.warning("library cache write failed for %s: %s", path, exc)
            future.set_result(data)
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

    def _disk_is_low(self, incoming: int = 0) -> bool:
        try:
            usage = os.statvfs(self.root)
        except OSError:
            # Missing/unreadable cache root or unknown filesystem stats is not
            # evidence of free space.  Bypass instead of filling the disk.
            return True
        return usage.f_bavail * usage.f_frsize < self.min_free_bytes + max(0, int(incoming))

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
        """All regular files under the cache root (used for diagnostics)."""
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

    def _valid_cache_path(self, path: Path) -> bool:
        """Only paths created by ``path_for`` may ever be evicted."""
        if not _CHUNK_RE.match(path.name):
            return False
        try:
            rel = path.relative_to(self.root)
            parts = rel.parts
        except ValueError:
            return False
        if len(parts) != 5:
            return False
        library, prefix, digest, namespace, _chunk = parts
        if not library.isdigit():
            return False
        if not _NAMESPACE_RE.match(namespace):
            return False
        if not (digest == "nohash" or _SHA_RE.match(digest)):
            return False
        if digest == "nohash":
            if prefix != "no":
                return False
        elif prefix != digest[:2]:
            return False
        try:
            if path.is_symlink() or not path.is_file():
                return False
            # The resolved path must still live under the resolved root.
            root = self.root.resolve()
            resolved = path.resolve()
            resolved.relative_to(root)
        except (OSError, ValueError):
            return False
        return True

    def _valid_files(self) -> list[tuple[int, int, Path]]:
        """Only committed chunk files; never temporary or foreign files."""
        rows: list[tuple[int, int, Path]] = []
        if not self.root.exists():
            return rows
        for directory, dirs, names in os.walk(self.root, followlinks=False):
            dirs[:] = [d for d in dirs if not (Path(directory) / d).is_symlink()]
            for name in names:
                if name.startswith(".") or not name.endswith(".bin"):
                    continue
                path = Path(directory) / name
                if not self._valid_cache_path(path):
                    continue
                try:
                    stat = path.stat()
                except OSError:
                    continue
                rows.append((stat.st_mtime_ns, stat.st_size, path))
        return rows

    def _usage(self) -> int:
        return sum(size for _mtime, size, _path in self._valid_files())

    def _ensure_usage(self) -> int:
        self._rebuild_index()
        assert self._usage_bytes is not None
        return self._usage_bytes

    def _rebuild_index(self) -> None:
        self._index = {
            path: (mtime, size) for mtime, size, path in self._valid_files()
        }
        self._usage_bytes = sum(size for _mtime, size in self._index.values())

    def _install_budget(self, incoming: int) -> bool:
        """Reserve enough hard-cap and disk headroom before writing a chunk.

        Called under the per-instance budget lock.  The hard cap is a strict
        ceiling (incoming larger than the whole cache is bypassed); the soft
        cap is the eviction target.  Different processes cannot share an exact
        in-memory count, so a periodic scan and conservative statvfs check are
        used instead of pretending the limit is global.
        """
        if self.max_bytes <= 0:
            return False
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            self._root_ready = True
        except OSError:
            return False
        if self._index is None or (self._writes and self._writes % EVICT_INTERVAL == 0):
            self._rebuild_index()
        assert self._usage_bytes is not None
        if incoming > self.max_bytes:
            self.bypasses += 1
            return False
        if self._disk_is_low(incoming):
            self.evict_until_free()
            if self._disk_is_low(incoming):
                self.bypasses += 1
                return False
        if self._usage_bytes + incoming > self.max_bytes:
            self._evict_to(max(0, self.max_bytes - incoming))
            if self._usage_bytes + incoming > self.max_bytes:
                self.bypasses += 1
                return False
        target = self.soft_bytes
        if self._usage_bytes + incoming > target:
            self._evict_to(max(0, target - incoming))
        return True

    def _evict_to(self, target: int) -> int:
        """Drop oldest valid chunks until tracked usage is at or below target."""
        if target < 0:
            target = 0
        if self._index is None:
            self._rebuild_index()
        assert self._index is not None
        total = sum(size for _mtime, size in self._index.values())
        removed = 0
        for path, (_mtime, size) in sorted(
            self._index.items(), key=lambda item: item[1][0]
        ):
            if total <= target:
                break
            try:
                path.unlink()
                self._index.pop(path, None)
                total -= size
                removed += 1
            except OSError:
                continue
        self._usage_bytes = total
        if removed:
            self.evictions += removed
            log.info("library cache evicted %d chunks (%s bytes left)", removed, total)
        return removed

    def evict_until_free(self) -> int:
        """Drop oldest disposable chunks until the disk is above the floor."""
        if self.min_free_bytes <= 0 or not self.root.exists():
            return 0
        try:
            usage = shutil.disk_usage(self.root)
        except OSError:
            return 0
        target = self.min_free_bytes + 512 * 1024 * 1024
        if usage.free >= target:
            return 0
        if self._index is None:
            self._rebuild_index()
        assert self._index is not None
        total = sum(size for _mtime, size in self._index.values())
        removed = 0
        for path, (_mtime, size) in sorted(
            list(self._index.items()), key=lambda item: item[1][0]
        ):
            try:
                path.unlink()
                self._index.pop(path, None)
                total -= size
                removed += 1
            except OSError:
                continue
            if removed % 32 == 0:
                try:
                    if shutil.disk_usage(self.root).free >= target:
                        break
                except OSError:
                    break
        self._usage_bytes = total
        if removed:
            self.evictions += removed
            log.info("library cache pressure evicted %d chunks", removed)
        return removed

    def evict(self) -> int:
        """Drop least-recently-used valid chunks until under the soft cap."""
        if self.max_bytes <= 0:
            return 0
        return self._evict_to(self.soft_bytes)

    def stats(self) -> dict:
        valid = self._valid_files()
        all_files = self._files()
        valid_paths = {path for _mtime, _size, path in valid}
        temp = [
            (mtime, size, path)
            for mtime, size, path in all_files
            if path not in valid_paths and path.name.startswith(".")
        ]
        return {
            "chunk_bytes": self.chunk_bytes,
            "max_bytes": self.max_bytes,
            "soft_bytes": self.soft_bytes,
            "bytes": sum(size for _mtime, size, _path in valid),
            "chunks": len(valid),
            "temp_chunks": len(temp),
            "temp_bytes": sum(size for _mtime, size, _path in temp),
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
            canonical_channel_id(channel_id or 0),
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
        observer=None,
    ) -> types.Message:
        key = self._key(
            library,
            message_id,
            version=version,
            channel_id=channel_id,
            document_id=document_id,
            document_size=document_size,
        )
        # A legacy row has no per-part document identity.  Never reuse a
        # cached message under an empty namespace: an equal-length replacement
        # could otherwise be served from the old document.  Fetch once, then
        # key the cache by the identity actually observed.
        cached = None if force or not document_id else self._rows.get(key)
        if cached is not None:
            document = self._document(cached)
            expected_channel = canonical_channel_id(channel_id or 0)
            if (
                document is not None
                and int(getattr(cached, "id", 0) or 0) == int(message_id)
                and (not document_id or str(getattr(document, "id", "")) == str(document_id))
                and (not document_size or int(getattr(document, "size", 0) or 0) == int(document_size))
                and (not expected_channel or message_matches_channel(cached, expected_channel))
            ):
                self._rows.move_to_end(key)
                return cached
            self._rows.pop(key, None)
        client = runtime.client
        if client is None:
            raise MissingPart("account is not connected")
        peer = self._peer(library)
        try:
            if observer is not None:
                observer.note_metadata_call()
            message = await client.get_messages(peer, ids=int(message_id))
        except (errors.ChannelInvalidError, errors.ChannelPrivateError, ValueError):
            # The stored access hash may belong to a previous session or a channel
            # that was migrated; one entity lookup is cheaper than failing a stream.
            if observer is not None:
                observer.note_metadata_call()
            entity = await client.get_entity(types.PeerChannel(int(library.channel_id)))
            library.channel_access_hash = int(getattr(entity, "access_hash", 0) or 0)
            if observer is not None:
                observer.note_metadata_call()
            message = await client.get_messages(self._peer(library), ids=int(message_id))
        if message is None or getattr(message, "document", None) is None:
            raise MissingPart(f"message {message_id} has no document")
        if int(getattr(message, "id", 0) or 0) != int(message_id):
            raise MissingPart(f"Telegram returned message {getattr(message, 'id', None)} for {message_id}")
        document = message.document
        observed_document_id = str(getattr(document, "id", "") or "")
        if not observed_document_id:
            raise MissingPart(f"message {message_id} has no document identity")
        if document_id and observed_document_id != str(document_id):
            raise MissingPart(f"message {message_id} no longer holds the expected document")
        if document_size and int(getattr(document, "size", 0) or 0) != int(document_size):
            raise MissingPart(f"message {message_id} document size changed")
        expected_channel = canonical_channel_id(channel_id or int(getattr(library, "channel_id", 0) or 0))
        if expected_channel and not message_matches_channel(message, expected_channel):
            raise MissingPart(f"message {message_id} belongs to another channel")
        if not document_id:
            key = self._key(
                library,
                message_id,
                version=version,
                channel_id=channel_id,
                document_id=observed_document_id,
                document_size=document_size,
            )
        self._rows[key] = message
        while len(self._rows) > self.capacity:
            self._rows.popitem(last=False)
        return message
