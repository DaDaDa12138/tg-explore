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
import errno
import hashlib
import json
import logging
import os
import re
import shutil
import threading
import time
from collections import OrderedDict
from contextlib import asynccontextmanager
from datetime import datetime, timezone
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
# Active cache governance (iteration 069).  The cache is owned by this process:
# InstanceLock refuses a second instance on the same data directory, so the
# in-memory index, leases and status file describe the only writer.
CACHE_MODES = ("off", "report_only", "enforce")
CACHE_STATUS_SCHEMA = "tgcopy-cache-governance-1"
DEFAULT_CACHE_TTL_SECONDS = 14 * 24 * 3600
INODE_FLOOR = 2048
STATUS_INTERVAL_SECONDS = 15.0
# Idle heartbeat: republish the snapshot even without cache traffic so the host
# sees a fresh generated_at (host stale threshold is 900 s).
STATUS_HEARTBEAT_SECONDS = 20.0
STATUS_LOG_INTERVAL_SECONDS = 60.0
_SHA_RE = re.compile(r"^[0-9a-fA-F]{64}$")

def status_error_code(exc: OSError) -> str:
    """Bounded short code for a failed status publish (no paths, no errno text)."""
    code = exc.errno
    if code in (errno.EACCES, errno.EPERM):
        return "permission_denied"
    if code == errno.ENOTDIR:
        return "not_dir"
    if code == errno.ENOSPC:
        return "no_space"
    if code == errno.EROFS:
        return "read_only"
    return "io_error"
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
        mode: str = "off",
        high_watermark_bytes: int | None = None,
        low_watermark_bytes: int | None = None,
        ttl_seconds: int = 0,
        status_path: Path | None = None,
        status_interval_seconds: float = STATUS_INTERVAL_SECONDS,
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
        # Governance is opt-in: "off" keeps the legacy behaviour, "report_only"
        # records what enforce would do without changing eviction, "enforce"
        # applies the high/low watermark and TTL.
        self.mode = mode if mode in CACHE_MODES else "off"
        high = int(high_watermark_bytes or 0)
        if high <= 0:
            high = self.max_bytes
        if self.max_bytes > 0:
            high = min(high, self.max_bytes)
        else:
            high = 0
        low = int(low_watermark_bytes or 0)
        if low <= 0:
            low = high * 4 // 5
        self.high_watermark_bytes = max(0, high)
        self.low_watermark_bytes = max(0, min(low, self.high_watermark_bytes))
        self.ttl_seconds = max(0, int(ttl_seconds))
        self.status_path = Path(status_path) if status_path is not None else None
        self.status_interval_seconds = max(0.0, float(status_interval_seconds))
        self.hits = 0
        self.misses = 0
        self.evictions = 0
        self.evictions_bytes = 0
        self.bypasses = 0
        self._bypass_reasons: dict[str, int] = {}
        self._leases: dict[Path, int] = {}
        self._leases_lock = threading.Lock()
        self._inflight: dict[str, asyncio.Future[bytes]] = {}
        self._lock = asyncio.Lock()
        self._budget_lock = asyncio.Lock()
        self._writes = 0
        self._usage_bytes: int | None = None
        self._index: dict[Path, tuple[int, int]] | None = None
        self._root_ready = False
        self._would_evict_bytes = 0
        self._last_action = "none"
        self._last_action_at: str | None = None
        self._last_action_bytes = 0
        self._skip_reason = ""
        self._last_status_at = 0.0
        # Status publish state (iteration 070): the snapshot is published from a
        # worker thread and failures are recorded instead of swallowed.
        self._status_generation = 0
        self._status_last_success_at: str | None = None
        self._status_last_attempt_at: str | None = None
        self._status_error_code: str | None = None
        self._status_error_at: str | None = None
        self._status_failures = 0
        self._status_log_at = 0.0
        self._status_event: asyncio.Event | None = None
        self._status_task: asyncio.Task | None = None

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
            self._note_bypass("disabled")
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
                await self._await_thread(self.evict_until_free)
            self._note_bypass("disk_low")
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
                    if not await self._await_thread(self._install_budget, len(data)):
                        # _install_budget records the specific bypass reason.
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
                    await self._await_thread(self._store, path, data)
                    if self._usage_bytes is not None:
                        self._usage_bytes += len(data) - old_size
                    if self._index is not None:
                        self._index[path] = (time.time_ns(), len(data))
                    self.misses += 1
                    if observer is not None:
                        observer.cache_miss()
                    self._writes += 1
                    if self._usage_bytes is not None and self._usage_bytes > self.soft_bytes:
                        await self._await_thread(self.evict)
            except OSError as exc:
                # A full/read-only cache is disposable: serve this read from
                # memory and let the next request retry the cache.
                self._note_bypass("write_failed")
                log.warning("library cache write failed for %s: %s", path, exc)
            self._maybe_write_status()
            future.set_result(data)
            return data
        except asyncio.CancelledError:
            future.cancel()
            raise
        except BaseException as exc:
            if not future.done():
                future.set_exception(exc)
                # Mark the exception retrieved: with no coalesced waiter the
                # owner's re-raise is the only consumer and asyncio would log
                # "Future exception was never retrieved" at loop shutdown.
                future.exception()
            raise
        finally:
            async with self._lock:
                self._inflight.pop(key, None)

    # ------------------------------------------------------------------
    # Active cache governance (iteration 069)
    # ------------------------------------------------------------------

    def _now_iso(self) -> str:
        return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

    def _note_bypass(self, reason: str) -> None:
        self.bypasses += 1
        self._bypass_reasons[reason] = self._bypass_reasons.get(reason, 0) + 1

    def _lease_acquire(self, path: Path) -> None:
        with self._leases_lock:
            self._leases[path] = self._leases.get(path, 0) + 1

    def _lease_release(self, path: Path) -> None:
        with self._leases_lock:
            count = self._leases.get(path, 0)
            if count <= 1:
                self._leases.pop(path, None)
            else:
                self._leases[path] = count - 1

    def _is_leased(self, path: Path) -> bool:
        with self._leases_lock:
            return self._leases.get(path, 0) > 0

    def lease_counts(self) -> tuple[int, int]:
        """Return (active leases, bytes pinned by active leases)."""
        with self._leases_lock:
            items = list(self._leases.items())
        active = sum(count for _path, count in items)
        pinned = 0
        for path, _count in items:
            try:
                stat = path.lstat()
            except OSError:
                continue
            pinned += int(stat.st_size)
        return active, pinned

    @asynccontextmanager
    async def lease_path(self, path: Path):
        """Pin one committed chunk while an ASGI response is yielding it.

        Eviction skips leased paths, so a slow client cannot have the file
        unlinked underneath the egress loop. The lease is always released in
        finally; cancellation and shutdown unwind it the same way.
        """
        self._lease_acquire(path)
        try:
            yield path
        finally:
            self._lease_release(path)

    def _inodes_ok(self) -> bool:
        try:
            usage = os.statvfs(self.root)
        except OSError:
            return False
        if usage.f_files <= 0:
            return True
        return usage.f_favail >= INODE_FLOOR

    def _all_evictable_leased(self) -> bool:
        if self._index is None:
            self._rebuild_index()
        assert self._index is not None
        if not self._index:
            return False
        with self._leases_lock:
            for path in self._index:
                if self._leases.get(path, 0) <= 0:
                    return False
        return True

    def _expired_count(self, now: float | None = None) -> int:
        if self.ttl_seconds <= 0:
            return 0
        now = time.time() if now is None else now
        cutoff_ns = int((now - self.ttl_seconds) * 1_000_000_000)
        return sum(
            1 for mtime, _size, _path in self._valid_files() if mtime < cutoff_ns
        )

    def _evict_expired(self, now: float | None = None) -> int:
        if self.ttl_seconds <= 0:
            return 0
        now = time.time() if now is None else now
        cutoff_ns = int((now - self.ttl_seconds) * 1_000_000_000)
        if self._index is None:
            self._rebuild_index()
        assert self._index is not None
        removed = 0
        removed_bytes = 0
        for path, (mtime, size) in list(self._index.items()):
            if mtime >= cutoff_ns:
                continue
            if self._is_leased(path):
                continue
            try:
                path.unlink()
            except OSError:
                continue
            self._index.pop(path, None)
            removed += 1
            removed_bytes += size
        if removed:
            self._usage_bytes = max(0, (self._usage_bytes or 0) - removed_bytes)
            self.evictions += removed
            self.evictions_bytes += removed_bytes
            self._last_action = "evict_expired"
            self._last_action_at = self._now_iso()
            self._last_action_bytes = removed_bytes
            log.info("library cache ttl evicted %d chunks (%d bytes)", removed, removed_bytes)
        return removed

    async def _await_thread(self, fn, *args):
        """Run a blocking cache mutation and keep the budget lock until it ends.

        Cancelling a task that awaits ``asyncio.to_thread`` does not stop the
        worker thread.  If the lock were released on cancellation, the next
        task could enter ``_install_budget``/``_store``/``evict`` while the
        abandoned thread is still mutating the usage counters.  Wait for the
        thread to finish, then propagate the cancellation.
        """
        task = asyncio.ensure_future(asyncio.to_thread(fn, *args))
        cancelled = False
        while True:
            try:
                result = await asyncio.shield(task)
                break
            except asyncio.CancelledError:
                if task.done() and task.cancelled():
                    raise
                cancelled = True
                continue
            except BaseException:
                if cancelled:
                    raise asyncio.CancelledError from None
                raise
        if cancelled:
            raise asyncio.CancelledError
        return result

    def _publish_state(self) -> dict:
        return {
            "ok": self._status_error_code is None and self._status_last_success_at is not None,
            "generation": self._status_generation,
            "last_attempt_at": self._status_last_attempt_at,
            "last_success_at": self._status_last_success_at,
            "last_error_code": self._status_error_code,
            "last_error_at": self._status_error_at,
            "failures": self._status_failures,
        }

    def _status_snapshot(self) -> dict:
        """Counter snapshot taken on the event loop; no directory walking."""
        active, pinned = self.lease_counts()
        return {
            "captured_at": self._now_iso(),
            "mode": self.mode,
            "high_watermark_bytes": self.high_watermark_bytes,
            "low_watermark_bytes": self.low_watermark_bytes,
            "max_bytes": self.max_bytes,
            "soft_bytes": self.soft_bytes,
            "active_leases": active,
            "pinned_bytes": pinned,
            "ttl_seconds": self.ttl_seconds,
            "hits": self.hits,
            "misses": self.misses,
            "evictions": self.evictions,
            "evictions_bytes": self.evictions_bytes,
            "bypasses": self.bypasses,
            "bypass_reasons": dict(self._bypass_reasons),
            "would_evict_bytes": self._would_evict_bytes,
            "last_action": self._last_action,
            "last_action_at": self._last_action_at,
            "last_action_bytes": self._last_action_bytes,
            "skip_reason": self._skip_reason,
        }

    def _maybe_write_status(self) -> None:
        if self.status_path is None:
            return
        now_mono = time.monotonic()
        if now_mono - self._last_status_at < self.status_interval_seconds:
            return
        self._last_status_at = now_mono
        event = self._status_event
        if event is not None:
            # A publisher task owns the writes: wake it and let it run the
            # directory walk in a worker thread.
            event.set()
            return
        try:
            self.write_status()
        except Exception:
            log.warning("library cache status publish failed unexpectedly", exc_info=True)

    def _status_payload(self, snapshot: dict | None = None) -> dict:
        snap = snapshot if snapshot is not None else self._status_snapshot()
        valid = self._valid_files()
        all_files = self._files()
        valid_paths = {path for _mtime, _size, path in valid}
        temp = [
            (mtime, size, path)
            for mtime, size, path in all_files
            if path not in valid_paths and path.name.startswith(".")
        ]
        ttl = int(snap["ttl_seconds"])
        expired = 0
        if ttl > 0:
            cutoff_ns = int((time.time() - ttl) * 1_000_000_000)
            expired = sum(1 for mtime, _size, _path in valid if mtime < cutoff_ns)
        return {
            "schema": CACHE_STATUS_SCHEMA,
            "generated_at": snap["captured_at"],
            "published_at": self._now_iso(),
            "pid": os.getpid(),
            "mode": snap["mode"],
            "high_watermark_bytes": snap["high_watermark_bytes"],
            "low_watermark_bytes": snap["low_watermark_bytes"],
            "max_bytes": snap["max_bytes"],
            "soft_bytes": snap["soft_bytes"],
            "bytes": sum(size for _mtime, size, _path in valid),
            "chunks": len(valid),
            "temp_chunks": len(temp),
            "temp_bytes": sum(size for _mtime, size, _path in temp),
            "active_leases": snap["active_leases"],
            "pinned_bytes": snap["pinned_bytes"],
            "ttl_seconds": ttl,
            "expired_chunks": expired,
            "hits": snap["hits"],
            "misses": snap["misses"],
            "evictions": snap["evictions"],
            "evictions_bytes": snap["evictions_bytes"],
            "bypasses": snap["bypasses"],
            "bypass_reasons": snap["bypass_reasons"],
            "would_evict_bytes": snap["would_evict_bytes"],
            "last_action": snap["last_action"],
            "last_action_at": snap["last_action_at"],
            "last_action_bytes": snap["last_action_bytes"],
            "skip_reason": snap["skip_reason"],
            "publish": self._publish_state(),
        }

    def _write_status(self, snapshot: dict) -> bool:
        """Build and atomically publish one snapshot; never raises OSError."""
        if self.status_path is None:
            return True
        attempt_at = self._now_iso()
        self._status_last_attempt_at = attempt_at
        next_generation = self._status_generation + 1
        payload = self._status_payload(snapshot)
        payload["publish"] = {
            "ok": True,
            "generation": next_generation,
            "last_attempt_at": attempt_at,
            "last_success_at": attempt_at,
            "last_error_code": None,
            "last_error_at": self._status_error_at,
            "failures": 0,
        }
        temp = self.status_path.with_name(
            f".{self.status_path.name}.{os.getpid()}.{time.monotonic_ns()}.tmp"
        )
        try:
            self.status_path.parent.mkdir(parents=True, exist_ok=True)
            temp.write_text(json.dumps(payload, ensure_ascii=False, sort_keys=True), encoding="utf-8")
            os.chmod(temp, 0o640)
            os.replace(temp, self.status_path)
        except OSError as exc:
            code = status_error_code(exc)
            self._status_failures += 1
            self._status_error_code = code
            self._status_error_at = attempt_at
            now_mono = time.monotonic()
            if now_mono - self._status_log_at >= STATUS_LOG_INTERVAL_SECONDS:
                self._status_log_at = now_mono
                log.warning(
                    "library cache status publish failed: code=%s failures=%d target=%s error=%s",
                    code, self._status_failures, self.status_path, exc,
                )
            return False
        finally:
            try:
                temp.unlink()
            except OSError:
                pass
        self._status_generation = next_generation
        self._status_last_success_at = attempt_at
        self._status_error_code = None
        self._status_failures = 0
        return True

    def write_status(self) -> bool:
        """Synchronous publish (boot path, scripts, fallback without a publisher)."""
        if self.status_path is None:
            return True
        return self._write_status(self._status_snapshot())

    async def publish_status(self) -> bool:
        """Publish off the event loop with an event-loop-side counter snapshot."""
        if self.status_path is None:
            return True
        snapshot = self._status_snapshot()
        return await asyncio.to_thread(self._write_status, snapshot)

    def start_status_publisher(self, heartbeat_seconds: float = STATUS_HEARTBEAT_SECONDS) -> None:
        if self.status_path is None or self._status_task is not None:
            return
        self._status_event = asyncio.Event()
        self._status_task = asyncio.create_task(self._status_loop(max(0.5, float(heartbeat_seconds))))

    def stop_status_publisher(self) -> None:
        task = self._status_task
        self._status_task = None
        self._status_event = None
        if task is not None and not task.done():
            task.cancel()

    async def _status_loop(self, heartbeat_seconds: float) -> None:
        while True:
            event = self._status_event
            try:
                if event is not None:
                    await asyncio.wait_for(event.wait(), timeout=heartbeat_seconds)
                else:
                    await asyncio.sleep(heartbeat_seconds)
            except asyncio.TimeoutError:
                pass
            if event is not None:
                event.clear()
            await self.publish_status()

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
        """Reserve hard-cap, governance and disk headroom before writing a chunk.

        Called under the per-instance budget lock.  In "enforce" mode the high
        watermark is the admission ceiling and the low watermark the eviction
        target; chunks leased by an active egress or the TTL pass are never
        evicted, and a cache where every chunk is pinned stops accepting writes
        instead of growing past its budget.  "report_only" keeps legacy
        eviction but records the bytes enforce would have reclaimed.
        """
        if self.max_bytes <= 0:
            return False
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            self._root_ready = True
        except OSError:
            self._note_bypass("root_unavailable")
            return False
        if self._index is None or (self._writes and self._writes % EVICT_INTERVAL == 0):
            self._rebuild_index()
        assert self._usage_bytes is not None
        if incoming > self.max_bytes:
            self._note_bypass("oversized")
            return False
        if self._disk_is_low(incoming):
            self.evict_until_free()
            if self._disk_is_low(incoming):
                self._note_bypass("disk_low")
                return False
        if not self._inodes_ok():
            self._note_bypass("inodes_low")
            return False
        if self.mode == "enforce" and self.high_watermark_bytes > 0:
            if self.ttl_seconds > 0:
                self._evict_expired()
            if self._usage_bytes + incoming > self.high_watermark_bytes:
                target = max(0, self.low_watermark_bytes - incoming)
                self._evict_to(target)
                if self._usage_bytes + incoming > self.high_watermark_bytes:
                    reason = "all_pinned" if self._all_evictable_leased() else "budget_exceeded"
                    self._skip_reason = reason
                    self._note_bypass(reason)
                    return False
        elif self.mode == "report_only" and self.high_watermark_bytes > 0:
            if self._usage_bytes + incoming > self.high_watermark_bytes:
                projected = self._usage_bytes + incoming - self.low_watermark_bytes
                self._would_evict_bytes = max(self._would_evict_bytes, projected)
        if self._usage_bytes + incoming > self.max_bytes:
            self._evict_to(max(0, self.max_bytes - incoming))
            if self._usage_bytes + incoming > self.max_bytes:
                self._note_bypass("budget_exceeded")
                return False
        if self.mode == "enforce":
            # High-watermark admission above already evicted down to the low
            # target; keep the hysteresis instead of evicting on every write.
            return True
        target = self.soft_bytes
        if self._usage_bytes + incoming > target:
            self._evict_to(max(0, target - incoming))
        return True

    def _evict_to(self, target: int) -> int:
        """Drop oldest unleased valid chunks until tracked usage is at or below target."""
        if target < 0:
            target = 0
        if self._index is None:
            self._rebuild_index()
        assert self._index is not None
        total = sum(size for _mtime, size in self._index.values())
        removed = 0
        removed_bytes = 0
        for path, (_mtime, size) in sorted(
            self._index.items(), key=lambda item: item[1][0]
        ):
            if total <= target:
                break
            if self._is_leased(path):
                continue
            try:
                path.unlink()
                self._index.pop(path, None)
                total -= size
                removed += 1
                removed_bytes += size
            except OSError:
                continue
        self._usage_bytes = total
        if removed:
            self.evictions += removed
            self.evictions_bytes += removed_bytes
            self._last_action = "evict"
            self._last_action_at = self._now_iso()
            self._last_action_bytes = removed_bytes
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
        removed_bytes = 0
        for path, (_mtime, size) in sorted(
            list(self._index.items()), key=lambda item: item[1][0]
        ):
            if self._is_leased(path):
                continue
            try:
                path.unlink()
                self._index.pop(path, None)
                total -= size
                removed += 1
                removed_bytes += size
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
            self.evictions_bytes += removed_bytes
            self._last_action = "evict_free"
            self._last_action_at = self._now_iso()
            self._last_action_bytes = removed_bytes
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
        active_leases, pinned_bytes = self.lease_counts()
        self._maybe_write_status()
        return {
            "chunk_bytes": self.chunk_bytes,
            "max_bytes": self.max_bytes,
            "soft_bytes": self.soft_bytes,
            "bytes": sum(_size for _mtime, _size, _path in valid),
            "chunks": len(valid),
            "temp_chunks": len(temp),
            "temp_bytes": sum(_size for _mtime, _size, _path in temp),
            "hits": self.hits,
            "misses": self.misses,
            "evictions": self.evictions,
            "evictions_bytes": self.evictions_bytes,
            "bypasses": self.bypasses,
            "bypass_reasons": dict(self._bypass_reasons),
            "mode": self.mode,
            "high_watermark_bytes": self.high_watermark_bytes,
            "low_watermark_bytes": self.low_watermark_bytes,
            "ttl_seconds": self.ttl_seconds,
            "expired_chunks": self._expired_count(),
            "active_leases": active_leases,
            "pinned_bytes": pinned_bytes,
            "would_evict_bytes": self._would_evict_bytes,
            "last_action": self._last_action,
            "last_action_at": self._last_action_at,
            "last_action_bytes": self._last_action_bytes,
            "skip_reason": self._skip_reason,
            "status_configured": self.status_path is not None,
            "status_publish": self._publish_state(),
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
