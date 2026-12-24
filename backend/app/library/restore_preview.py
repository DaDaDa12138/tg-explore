"""Read-only restore previews built from immutable manifest generations.

This module intentionally has no network, media-file, or write path.  It reads
one selected manifest generation (or a legacy job pointer when no ledger row
exists), verifies the stored UTF-8 bytes against their recorded digest/size and
scope, and compares only the paths named by that manifest with the current
library index.  The result is a report for an operator to review; it is never
an instruction to apply anything.
"""

from __future__ import annotations

import asyncio
import base64
import contextvars
import hashlib
import json
import re
import threading
import weakref
from collections.abc import Mapping
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import datetime, timezone
from types import MappingProxyType
from typing import Any

from sqlalchemy import (
    LargeBinary,
    and_,
    case,
    cast,
    exists,
    func,
    literal,
    null,
    or_,
    select,
)
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import defer

from app.config import get_settings
from app.db.models import (
    Library,
    LibraryFile,
    LibraryFileVersion,
    LibraryJob,
    LibraryManifestGeneration,
    LibraryPart,
)
from app.library import importer
from app.library.manifest_contract import (
    ACCEPTED_SCOPE_EVIDENCE,
    MANIFEST_ERROR_STATUS,
    EnvelopeExpected,
    ManifestContractError,
    StrictJsonError,
    base_verification,
    normalize_uuid,
    strict_json_equal,
    validate_envelope,
    validate_strict_json_value,
    validate_verification_evidence,
)
from app.utils import now, utc_iso

MAX_MANIFEST_BYTES = 8 * 1024 * 1024
MAX_MANIFEST_FILES = 10_000
MAX_MANIFEST_PARTS = 50_000
# The configured admission reserve covers the raw manifest plus a bounded
# amount of parsing/report scratch.  Once the actual payload size is known we
# top the reservation up to this conservative retained-memory estimate (see
# the RSS measurements documented in the Iteration 066 report).
_PREVIEW_RETAINED_MULTIPLIER = 16
_PREVIEW_RETAINED_OVERHEAD_BYTES = 4 * 1024 * 1024
_PREVIEW_RETAINED_ESTIMATE_CAP = 160 * 1024 * 1024
_PREVIEW_RETAINED_TOPUP_THRESHOLD = 2 * 1024 * 1024
MAX_ERRORS_RETURNED = 100
MAX_ERROR_CHARS = 400
MAX_EXISTING_CHUNK = 400
CATEGORY_ORDER = (
    "unchanged",
    "added",
    "conflicts",
    "deleted_markers",
    "unknown",
    "missing",
)
SOURCE_LABELS = {
    "ledger": "账本 generation",
    "job_pointer": "历史任务指针",
}
PART_FIELDS = (
    "idx",
    "offset",
    "length",
    "message_id",
    "channel_id",
    "document_id",
    "document_dc_id",
    "document_size",
    "remote_account_id",
)


class RestorePreviewError(Exception):
    """Structured, operator-readable failure from a read-only preview."""

    def __init__(
        self,
        status_code: int,
        code: str,
        message: str,
        *,
        retry_after: int | None = None,
        **extra: Any,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retry_after = retry_after
        self.detail: dict[str, Any] = {"code": code, "message": message, **extra}
        if retry_after is not None:
            self.detail["retry_after"] = retry_after


@dataclass(frozen=True)
class MaterialIdentity:
    source: str = "ledger"
    generation_id: int | None = None
    job_id: int | None = None
    generation: int | None = None
    expected_uuid: str = ""
    expected_sha256: str = ""


@dataclass(frozen=True)
class Material:
    source: str
    generation_id: int | None
    job_id: int
    generation: int
    uuid: str
    sha256: str
    size: int
    state: str
    source_hash: str
    manifest_created_at: datetime | None
    created_at: datetime | None
    job_created_at: datetime | None
    job_status: str
    job_kind: str
    has_payload: bool
    receipt_complete: bool
    is_current_pointer: bool
    preview_ready: bool
    receipt: Mapping[str, Any]
    payload: str | None = None
    payload_bytes: int | None = None

    def __post_init__(self) -> None:
        # Frozen only protects attribute assignment; freeze the nested receipt
        # too so no worker or report builder can mutate an in-flight snapshot.
        object.__setattr__(self, "receipt", MappingProxyType(dict(self.receipt)))


@dataclass(frozen=True)
class _PreviewLibrary:
    id: int
    name: str
    account_id: int
    channel_id: int


@dataclass(frozen=True)
class _PreviewJob:
    id: int


@dataclass
class _PreviewPool:
    executor: ThreadPoolExecutor
    lock: threading.Lock
    pending: int = 0
    active: int = 0
    closing: bool = False


_PREVIEW_POOLS: dict[int, _PreviewPool] = {}
_PREVIEW_DRAINING: list[_PreviewPool] = []
_PREVIEW_POOLS_LOCK = threading.Lock()
_PREVIEW_ACCEPTING = True


def _retire_pool_if_drained(pool: _PreviewPool) -> None:
    with _PREVIEW_POOLS_LOCK:
        with pool.lock:
            drained = pool.closing and pool.pending == 0 and pool.active == 0
        if drained and pool in _PREVIEW_DRAINING:
            _PREVIEW_DRAINING.remove(pool)


def start_preview_workers() -> None:
    """Open a new lifecycle generation.  Called only by ASGI lifespan startup."""
    global _PREVIEW_ACCEPTING
    with _PREVIEW_POOLS_LOCK:
        _PREVIEW_ACCEPTING = True


def _preview_pool(workers: int) -> _PreviewPool:
    workers = max(1, int(workers))
    with _PREVIEW_POOLS_LOCK:
        if not _PREVIEW_ACCEPTING:
            raise RestorePreviewError(
                503,
                "preview_busy",
                "预演计算资源繁忙，请稍后重试。",
                retry_after=5,
            )
        pool = _PREVIEW_POOLS.get(workers)
        if pool is None:
            pool = _PreviewPool(
                executor=ThreadPoolExecutor(
                    max_workers=workers,
                    thread_name_prefix="tgcopy-preview",
                ),
                lock=threading.Lock(),
            )
            _PREVIEW_POOLS[workers] = pool
        return pool


def _submit_preview_cpu(
    function, *args, workers: int, waiters: int, on_start=None
) -> Future:
    pool = _preview_pool(workers)
    with pool.lock:
        if pool.closing:
            raise RestorePreviewError(
                503,
                "preview_busy",
                "预演计算资源繁忙，请稍后重试。",
                retry_after=5,
            )
        if pool.pending + pool.active >= workers + max(0, waiters):
            raise RestorePreviewError(
                503,
                "preview_busy",
                "预演计算资源繁忙，请稍后重试。",
                retry_after=5,
            )
        pool.pending += 1
    state = {"started": False}

    def runner():
        with pool.lock:
            pool.pending -= 1
            pool.active += 1
            state["started"] = True
        if on_start is not None:
            on_start()
        try:
            return function(*args)
        finally:
            with pool.lock:
                pool.active -= 1
            _retire_pool_if_drained(pool)

    try:
        future = pool.executor.submit(runner)
    except BaseException:
        with pool.lock:
            pool.pending -= 1
            closing = pool.closing
        _retire_pool_if_drained(pool)
        if closing:
            raise RestorePreviewError(
                503,
                "preview_busy",
                "预演计算资源繁忙，请稍后重试。",
                retry_after=5,
            ) from None
        raise

    def done(completed: Future) -> None:
        # A queued future cancelled before it starts never runs `runner`, so
        # release its queue reservation here. A running thread releases active
        # in its own finally block after the real function exits.
        if completed.cancelled():
            with pool.lock:
                if not state["started"]:
                    pool.pending -= 1
            _retire_pool_if_drained(pool)

    future.add_done_callback(done)
    return future


async def _run_preview_cpu(function, *args, lease=None):
    """Run one CPU phase on an owned, bounded thread pool.

    The admission lease is owned jointly by the request and the real future:
    a cancelled HTTP awaiter may stop waiting, but the lease keeps its worker
    token until the future is actually done. This is deliberately independent
    of AnyIO's cancellation behaviour.
    """
    settings = get_settings()
    workers = int(getattr(settings, "restore_preview_cpu_concurrency", 1) or 1)
    waiters = int(getattr(settings, "restore_preview_cpu_waiters", 8) or 0)
    timeout = float(getattr(settings, "restore_preview_cpu_timeout", 0) or 0)
    loop = asyncio.get_running_loop()
    signal = asyncio.Event()
    status = {"started": False, "done": False}

    def mark_started() -> None:
        status["started"] = True
        signal.set()

    def mark_done(_completed: Future) -> None:
        status["done"] = True
        signal.set()
        if lease is not None:
            lease.worker_finished()

    if lease is not None:
        lease.attach_worker()
    try:
        future = _submit_preview_cpu(
            function,
            *args,
            workers=workers,
            waiters=waiters,
            on_start=lambda: _call_soon_threadsafe(loop, mark_started),
        )
    except BaseException:
        if lease is not None:
            lease.detach_worker()
        raise

    def wake(completed: Future) -> None:
        _call_soon_threadsafe(loop, mark_done, completed)

    future.add_done_callback(wake)
    deadline = loop.time() + timeout if timeout > 0 else None
    try:
        # Timeout applies to queue admission only. Once the real thread starts
        # it may run to completion; cancelling the awaiter does not free its
        # pool slot or lease token.
        while not status["started"]:
            if status["done"]:
                raise RestorePreviewError(
                    503,
                    "preview_busy",
                    "预演计算资源繁忙，请稍后重试。",
                    retry_after=5,
                )
            signal.clear()
            if status["started"]:
                break
            if status["done"]:
                continue
            if deadline is not None:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError
                await asyncio.wait_for(signal.wait(), remaining)
            else:
                await signal.wait()
    except TimeoutError as exc:
        future.cancel()
        raise RestorePreviewError(
            503,
            "preview_busy",
            "预演计算资源繁忙，请稍后重试。",
            retry_after=5,
        ) from exc
    except asyncio.CancelledError:
        future.cancel()
        raise
    try:
        while not status["done"]:
            signal.clear()
            if status["done"]:
                break
            await signal.wait()
    except asyncio.CancelledError:
        future.cancel()
        raise
    return future.result()


def _call_soon_threadsafe(loop: asyncio.AbstractEventLoop, callback, *args) -> None:
    try:
        loop.call_soon_threadsafe(callback, *args)
    except RuntimeError:
        # The waiting task/loop is gone. The worker still releases its own pool
        # slot in its finally block; an admission state is owned by that loop
        # and is no longer observable once the loop is closed.
        pass


def shutdown_preview_workers() -> None:
    """Close the current lifecycle generation and cancel only unstarted work.

    The pool map stays empty and new registrations are refused until an
    explicit ASGI lifespan restart calls start_preview_workers().  Pools whose
    workers are still running remain tracked as draining so their leases are
    held until the real function returns.
    """
    global _PREVIEW_ACCEPTING
    with _PREVIEW_POOLS_LOCK:
        pools = list(_PREVIEW_POOLS.values())
        _PREVIEW_POOLS.clear()
        _PREVIEW_ACCEPTING = False
        _PREVIEW_DRAINING.extend(pools)
    for pool in pools:
        with pool.lock:
            pool.closing = True
        pool.executor.shutdown(wait=False, cancel_futures=True)
        _retire_pool_if_drained(pool)


@dataclass
class _PreviewAdmissionState:
    active: int = 0
    waiters: int = 0
    reserved: int = 0
    events: set[asyncio.Event] = field(default_factory=set)


_ADMISSION_STATES: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _PreviewAdmissionState]" = (
    weakref.WeakKeyDictionary()
)
_ADMISSION_LOCK = threading.Lock()
_CURRENT_PREVIEW_LEASE: contextvars.ContextVar[Any] = contextvars.ContextVar(
    "restore_preview_lease", default=None
)
def _admission_state(loop: asyncio.AbstractEventLoop) -> _PreviewAdmissionState:
    with _ADMISSION_LOCK:
        state = _ADMISSION_STATES.get(loop)
        if state is None:
            state = _PreviewAdmissionState()
            _ADMISSION_STATES[loop] = state
        return state


def _notify_admission_state(state: _PreviewAdmissionState) -> None:
    for event in tuple(state.events):
        event.set()


async def _wait_for_admission(
    state: _PreviewAdmissionState, predicate, timeout: float
) -> None:
    loop = asyncio.get_running_loop()
    if timeout <= 0:
        if not predicate():
            raise TimeoutError
        return
    deadline = loop.time() + timeout
    while not predicate():
        event = asyncio.Event()
        state.events.add(event)
        try:
            if predicate():
                break
            if deadline is not None:
                remaining = deadline - loop.time()
                if remaining <= 0:
                    raise TimeoutError
                await asyncio.wait_for(event.wait(), remaining)
            else:
                await event.wait()
        finally:
            state.events.discard(event)


class _PreviewLease:
    """Joint request/future ownership of one admission slot and its bytes.

    The request releases its claim when the ASGI handler context exits.  Every
    real CPU future holds a worker token until its done callback runs, and any
    result/response buffer holds a token until the buffer is freed.  Only when
    all three counts are zero is the slot returned to the admission state.
    """

    def __init__(
        self,
        *,
        state: _PreviewAdmissionState,
        loop: asyncio.AbstractEventLoop,
        configured_reserve: int,
        max_bytes: int,
        max_waiters: int,
        timeout: float,
    ) -> None:
        self.state = state
        self.loop = loop
        self.configured_reserve = configured_reserve
        self.reserved = configured_reserve
        self.max_bytes = max_bytes
        self.max_waiters = max_waiters
        self.timeout = timeout
        self.request_released = False
        self.workers = 0
        self.holds = 0
        self.released = False

    def attach_worker(self) -> None:
        if self.released:
            return
        self.workers += 1

    def detach_worker(self) -> None:
        if self.workers > 0:
            self.workers -= 1
        self._maybe_release()

    def worker_finished(self) -> None:
        self.detach_worker()

    def add_hold(self) -> None:
        if self.released:
            return
        self.holds += 1

    def release_hold_from_any_thread(self) -> None:
        _call_soon_threadsafe(self.loop, self.release_hold)

    def release_hold(self) -> None:
        if self.holds > 0:
            self.holds -= 1
        self._maybe_release()

    def release_request(self) -> None:
        if self.request_released:
            return
        self.request_released = True
        self._maybe_release()

    def _maybe_release(self) -> None:
        if self.released:
            return
        if not (self.request_released and self.workers == 0 and self.holds == 0):
            return
        self.released = True
        state = self.state
        state.active = max(0, state.active - 1)
        state.reserved = max(0, state.reserved - self.reserved)
        _notify_admission_state(state)

    async def ensure_reservation(self, required: int) -> None:
        required = max(int(required), self.configured_reserve)
        if required <= self.reserved:
            return
        if required > self.max_bytes:
            raise RestorePreviewError(
                503,
                "preview_busy",
                "预演计算资源繁忙，请稍后重试。",
                retry_after=5,
            )
        state = self.state
        delta = required - self.reserved
        loop = asyncio.get_running_loop()
        deadline = loop.time() + self.timeout
        while state.reserved + delta > self.max_bytes:
            if self.timeout <= 0 or state.waiters >= self.max_waiters:
                raise RestorePreviewError(
                    503,
                    "preview_busy",
                    "预演计算资源繁忙，请稍后重试。",
                    retry_after=5,
                )
            event = asyncio.Event()
            state.events.add(event)
            state.waiters += 1
            try:
                if state.reserved + delta <= self.max_bytes:
                    break
                if deadline is not None:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        raise TimeoutError
                    await asyncio.wait_for(event.wait(), remaining)
                else:
                    await event.wait()
            except TimeoutError as exc:
                raise RestorePreviewError(
                    503,
                    "preview_busy",
                    "预演计算资源繁忙，请稍后重试。",
                    retry_after=5,
                ) from exc
            finally:
                state.waiters -= 1
                state.events.discard(event)
        self.reserved = required
        state.reserved += delta
        _notify_admission_state(state)


def _preview_retained_estimate(payload_bytes: int, configured_reserve: int) -> int:
    """Conservative in-flight bytes for one preview admission lease.

    The configured 8 MiB reservation only covers the raw manifest text.  The
    worker additionally retains the parsed tree, existing-file/part rows, the
    report dict, and the serialized JSON response.  Measured on a 7.8 MiB
    manifest (10k files / 35k parts): verify peak +108 MiB, report/JSON +13 MiB,
    roughly 121 MiB total.  The 16x + 4 MiB estimate is capped at 160 MiB; it
    is intentionally conservative and is charged before the payload is loaded.
    The reservation applies per event loop and per process.  With the default
    two admission slots, a process needs at least ~2 * 132 MiB = 264 MiB of
    admission budget for two maximum-size manifests; deployment totals multiply
    that by the number of app processes.  Operators must raise
    restore_preview_admission_max_bytes (32 MiB is only enough for small
    manifests) and size the host accordingly.
    """
    payload_bytes = max(0, int(payload_bytes or 0))
    if payload_bytes <= _PREVIEW_RETAINED_TOPUP_THRESHOLD:
        return configured_reserve
    estimate = (
        payload_bytes * _PREVIEW_RETAINED_MULTIPLIER
        + _PREVIEW_RETAINED_OVERHEAD_BYTES
    )
    return max(configured_reserve, min(_PREVIEW_RETAINED_ESTIMATE_CAP, estimate))


@asynccontextmanager
async def _preview_admission():
    """Bound accepted preview requests, their waiters, and reserved bytes.

    Admission is established before `load_material` so a queued request does
    not already hold a manifest, parsed tree, existing-file list, or report.
    The deadline covers queue wait; CPU phases have their own bounded pool.
    """
    settings = get_settings()
    max_active = max(
        1, int(getattr(settings, "restore_preview_admission_concurrency", 2) or 2)
    )
    max_waiters = max(
        0, int(getattr(settings, "restore_preview_admission_waiters", 8) or 0)
    )
    reserve = max(
        1,
        int(
            getattr(
                settings,
                "restore_preview_admission_reserve_bytes",
                MAX_MANIFEST_BYTES,
            )
            or MAX_MANIFEST_BYTES
        ),
    )
    max_bytes = max(
        reserve,
        int(
            getattr(
                settings,
                "restore_preview_admission_max_bytes",
                32 * 1024 * 1024,
            )
            or 32 * 1024 * 1024
        ),
    )
    timeout = float(
        getattr(
            settings,
            "restore_preview_admission_timeout",
            getattr(settings, "restore_preview_cpu_timeout", 0),
        )
        or 0
    )
    loop = asyncio.get_running_loop()
    state = _admission_state(loop)
    can_admit = lambda: (
        state.active < max_active and state.reserved + reserve <= max_bytes
    )
    if not can_admit():
        if state.waiters >= max_waiters:
            raise RestorePreviewError(
                503,
                "preview_busy",
                "预演计算资源繁忙，请稍后重试。",
                retry_after=5,
            )
        state.waiters += 1
        try:
            await _wait_for_admission(state, can_admit, timeout)
        except TimeoutError as exc:
            raise RestorePreviewError(
                503,
                "preview_busy",
                "预演计算资源繁忙，请稍后重试。",
                retry_after=5,
            ) from exc
        finally:
            state.waiters -= 1
    state.active += 1
    state.reserved += reserve
    lease = _PreviewLease(
        state=state,
        loop=loop,
        configured_reserve=reserve,
        max_bytes=max_bytes,
        max_waiters=max_waiters,
        timeout=timeout,
    )
    token = _CURRENT_PREVIEW_LEASE.set(lease)
    try:
        yield lease
    finally:
        _CURRENT_PREVIEW_LEASE.reset(token)
        lease.release_request()


def _safe_filename_values(
    source: Any, uuid: Any, job_id: Any, generation: Any, suffix: str
) -> str:
    token = re.sub(r"[^A-Za-z0-9_-]", "", str(uuid or ""))[:12] or "unknown"
    return f"library-{source}-job-{job_id}-gen-{generation}-{token}-{suffix}.json"


def _safe_filename(material: Material, suffix: str = "manifest") -> str:
    return _safe_filename_values(
        material.source,
        material.uuid,
        material.job_id,
        material.generation,
        suffix,
    )


def _report_filename(report: Mapping[str, Any]) -> str:
    material = report.get("material") or {}
    return _safe_filename_values(
        material.get("source", ""),
        material.get("uuid", ""),
        material.get("job_id", 0),
        material.get("generation", 0),
        "restore-report",
    )


@dataclass
class PreviewReportHandle:
    """Explicit owner of the admission hold for a report mapping.

    The old implementation released the lease from __del__. Callers now
    receive this handle and must call close() or use it as a context manager;
    the HTTP response path owns the lease explicitly instead.
    """

    report: Mapping[str, Any]
    lease: Any
    _closed: bool = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self.lease.release_hold_from_any_thread()

    def __enter__(self) -> "PreviewReportHandle":
        return self

    def __exit__(self, *_exc: Any) -> None:
        self.close()


def _iso(value: datetime | None) -> str | None:
    return utc_iso(value)


def _parse_datetime(value: Any) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value
    text = str(value).strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except (ValueError, OverflowError, OSError):
        return None
    if parsed.tzinfo is not None:
        try:
            parsed = parsed.astimezone(timezone.utc).replace(tzinfo=None)
        except (ValueError, OverflowError, OSError):
            return None
    return parsed


def _receipt(gen: LibraryManifestGeneration | None, job: LibraryJob, *, pointer: bool) -> dict[str, Any]:
    if pointer:
        return {
            "state": "pointer_only",
            "complete": False,
            "message_id": int(job.manifest_message_id or 0) or None,
            "document_id": None,
            "peer_id": None,
            "document_dc_id": None,
            "document_size": None,
        }
    if gen is None:
        return {"state": "unknown", "complete": False}
    state = str(gen.state or "")
    return {
        "state": state,
        "complete": bool(
            state == "sent"
            and gen.message_id
            and gen.document_id
            and int(gen.peer_id or 0) > 0
            and int(gen.document_size or 0) > 0
        ),
        "message_id": gen.message_id,
        "document_id": gen.document_id,
        "peer_id": int(gen.peer_id or 0) or None,
        "document_dc_id": int(gen.document_dc_id or 0) or None,
        "document_size": int(gen.document_size or 0) or None,
    }


def _ledger_material(
    gen: LibraryManifestGeneration,
    job: LibraryJob,
    *,
    payload_bytes: int | None = None,
    payload: str | None = None,
    payload_loaded: bool = False,
) -> Material:
    payload_text = str(payload or "") if payload_loaded else None
    if payload_loaded:
        has_payload = bool(payload_text)
        payload_bytes_value = int(payload_bytes or 0)
    else:
        has_payload = bool(int(payload_bytes or 0))
        payload_bytes_value = int(payload_bytes or 0)
    sha256 = str(gen.sha256 or "")
    size = int(gen.size or 0)
    uuid = str(gen.uuid or "")
    generation = int(gen.generation or 0)
    preview_ready = bool(has_payload and sha256 and size > 0 and uuid and generation > 0)
    return Material(
        source="ledger",
        generation_id=int(gen.id),
        job_id=int(gen.job_id),
        generation=generation,
        uuid=uuid,
        sha256=sha256,
        size=size,
        state=str(gen.state or ""),
        source_hash=str(gen.source_hash or ""),
        manifest_created_at=gen.manifest_created_at,
        created_at=gen.created_at,
        job_created_at=job.created_at,
        job_status=str(job.status or ""),
        job_kind=str(job.kind or ""),
        has_payload=has_payload,
        receipt_complete=bool(_receipt(gen, job, pointer=False)["complete"]),
        is_current_pointer=bool(
            int(job.manifest_generation or 0) == generation and str(job.manifest_uuid or "") == uuid
        ),
        preview_ready=preview_ready,
        receipt=_receipt(gen, job, pointer=False),
        payload=payload_text,
        payload_bytes=payload_bytes_value,
    )


def _pointer_material(
    job: LibraryJob,
    *,
    payload_bytes: int | None = None,
    payload: str | None = None,
    payload_loaded: bool = False,
) -> Material:
    payload_text = str(payload or "") if payload_loaded else None
    if payload_loaded:
        has_payload = bool(payload_text)
        payload_bytes_value = int(payload_bytes or 0)
    else:
        has_payload = bool(int(payload_bytes or 0))
        payload_bytes_value = int(payload_bytes or 0)
    sha256 = str(job.manifest_sha256 or "")
    size = int(job.manifest_size or 0)
    uuid = str(job.manifest_uuid or "")
    generation = int(job.manifest_generation or 0)
    preview_ready = bool(has_payload and sha256 and size > 0 and uuid and generation > 0)
    return Material(
        source="job_pointer",
        generation_id=None,
        job_id=int(job.id),
        generation=generation,
        uuid=uuid,
        sha256=sha256,
        size=size,
        state="pointer",
        source_hash=str(job.manifest_source_hash or ""),
        manifest_created_at=job.manifest_created_at,
        created_at=job.manifest_created_at or job.created_at,
        job_created_at=job.created_at,
        job_status=str(job.status or ""),
        job_kind=str(job.kind or ""),
        has_payload=has_payload,
        receipt_complete=False,
        is_current_pointer=True,
        preview_ready=preview_ready,
        receipt=_receipt(None, job, pointer=True),
        payload=payload_text,
        payload_bytes=payload_bytes_value,
    )


def _material_note(material: Material) -> str:
    if not material.has_payload:
        return "原文为空，不能用于恢复预演。"
    if not material.preview_ready:
        return "SHA-256、大小、UUID 或 generation 元数据不完整，不能用于恢复预演。"
    if material.source == "job_pointer":
        return "未找到同代账本行；仅验证任务当前指针，不等同于 sent 账本。"
    if material.state != "sent":
        return "该账本行状态不是 sent；仅代表本地记录，不代表远端存在。"
    if not material.receipt_complete:
        return "本地状态为 sent，但发送回执字段不完整；不代表远端消息仍存在。"
    return "sent 仅为本地发送回执，不代表远端消息仍存在或可下载。"


def _material_label(material: Material) -> str:
    if material.source == "job_pointer":
        return "历史任务本地指针"
    state = material.state or "unknown"
    if state == "sent":
        label = "已发送账本" if material.receipt_complete else "已发送账本（回执不完整）"
    elif state == "pending":
        label = "待发送账本"
    elif state == "sending":
        label = "发送中账本"
    elif state == "failed":
        label = "发送失败账本"
    else:
        label = f"本地账本 · {state}"
    return label + (" · 当前指针" if material.is_current_pointer else " · 历史 generation")


def _material_dict(material: Material, *, checksum_state: str = "unverified") -> dict[str, Any]:
    return {
        "source": material.source,
        "source_label": SOURCE_LABELS.get(material.source, material.source),
        "generation_id": material.generation_id,
        "job_id": material.job_id,
        "generation": material.generation,
        "uuid": material.uuid,
        "sha256": material.sha256,
        "size": material.size,
        "state": material.state,
        "source_hash": material.source_hash,
        "manifest_created_at": _iso(material.manifest_created_at),
        "created_at": _iso(material.created_at),
        "job_created_at": _iso(material.job_created_at),
        "job_status": material.job_status,
        "job_kind": material.job_kind,
        "has_payload": material.has_payload,
        "receipt_complete": material.receipt_complete,
        "is_current_pointer": material.is_current_pointer,
        "preview_ready": material.preview_ready,
        "checksum_state": checksum_state,
        "label": _material_label(material),
        "note": _material_note(material),
        "filename": _safe_filename(material),
        "receipt": dict(material.receipt),
    }


def _materials_subquery(library_id: int):
    gen = LibraryManifestGeneration
    job = LibraryJob
    ledger = (
        select(
            literal("ledger").label("source"),
            gen.id.label("id"),
            gen.id.label("generation_id"),
            gen.job_id.label("job_id"),
            gen.generation.label("generation"),
            gen.uuid.label("uuid"),
            gen.sha256.label("sha256"),
            gen.size.label("size"),
            gen.state.label("state"),
            gen.source_hash.label("source_hash"),
            gen.manifest_created_at.label("manifest_created_at"),
            gen.created_at.label("created_at"),
            job.created_at.label("job_created_at"),
            job.status.label("job_status"),
            job.kind.label("job_kind"),
            func.coalesce(func.length(gen.payload), 0).label("payload_len"),
            gen.message_id.label("message_id"),
            gen.document_id.label("document_id"),
            gen.peer_id.label("peer_id"),
            gen.document_dc_id.label("document_dc_id"),
            gen.document_size.label("document_size"),
            case(
                (
                    and_(
                        job.manifest_generation == gen.generation,
                        job.manifest_uuid == gen.uuid,
                    ),
                    1,
                ),
                else_=0,
            ).label("is_current_pointer"),
        )
        .join(job, job.id == gen.job_id)
        .where(job.library_id == library_id)
    )

    pointer = select(
        literal("job_pointer").label("source"),
        job.id.label("id"),
        null().label("generation_id"),
        job.id.label("job_id"),
        job.manifest_generation.label("generation"),
        job.manifest_uuid.label("uuid"),
        job.manifest_sha256.label("sha256"),
        job.manifest_size.label("size"),
        literal("pointer").label("state"),
        job.manifest_source_hash.label("source_hash"),
        job.manifest_created_at.label("manifest_created_at"),
        job.created_at.label("created_at"),
        job.created_at.label("job_created_at"),
        job.status.label("job_status"),
        job.kind.label("job_kind"),
        func.coalesce(func.length(job.manifest_payload), 0).label("payload_len"),
        job.manifest_message_id.label("message_id"),
        null().label("document_id"),
        null().label("peer_id"),
        null().label("document_dc_id"),
        null().label("document_size"),
        literal(1).label("is_current_pointer"),
    ).where(
        job.library_id == library_id,
        func.coalesce(func.length(job.manifest_payload), 0) > 0,
        job.manifest_generation > 0,
        job.manifest_uuid != "",
        job.manifest_sha256 != "",
        job.manifest_size > 0,
        ~exists(
            select(gen.id).where(
                and_(
                    gen.job_id == job.id,
                    gen.generation == job.manifest_generation,
                )
            )
        ),
    )
    base = ledger.union_all(pointer).subquery("restore_material_base")
    has_payload = case((base.c.payload_len > 0, 1), else_=0).label("has_payload")
    receipt_complete = case(
        (
            and_(
                base.c.source == "ledger",
                base.c.state == "sent",
                base.c.message_id.is_not(None),
                base.c.document_id.is_not(None),
                base.c.peer_id > 0,
                base.c.document_size > 0,
            ),
            1,
        ),
        else_=0,
    ).label("receipt_complete")
    preview_ready = case(
        (
            and_(
                base.c.payload_len > 0,
                base.c.sha256 != "",
                base.c.size > 0,
                base.c.uuid != "",
                base.c.generation > 0,
            ),
            1,
        ),
        else_=0,
    ).label("preview_ready")
    sort_at = func.coalesce(base.c.manifest_created_at, base.c.created_at).label("sort_at")
    return select(
        base.c.source,
        base.c.id,
        base.c.generation_id,
        base.c.job_id,
        base.c.generation,
        base.c.uuid,
        base.c.sha256,
        base.c.size,
        base.c.state,
        base.c.source_hash,
        base.c.manifest_created_at,
        base.c.created_at,
        base.c.job_created_at,
        base.c.job_status,
        base.c.job_kind,
        base.c.payload_len,
        base.c.message_id,
        base.c.document_id,
        base.c.peer_id,
        base.c.document_dc_id,
        base.c.document_size,
        base.c.is_current_pointer,
        has_payload,
        receipt_complete,
        preview_ready,
        sort_at,
    ).subquery("restore_materials")


def _encode_cursor(sort_at: datetime, source: str, row_id: int) -> str:
    normalized = _parse_datetime(sort_at)
    if normalized is None:
        raise RestorePreviewError(500, "invalid_sort_time", "无法生成分页游标。")
    payload = {
        "v": 1,
        "sort_at": utc_iso(normalized),
        "source": source,
        "id": int(row_id),
    }
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _decode_cursor(value: str) -> tuple[datetime, str, int]:
    try:
        padded = value + "=" * (-len(value) % 4)
        data = json.loads(base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8"))
        sort_at = _parse_datetime(data.get("sort_at"))
        source = str(data.get("source") or "")
        row_id = int(data.get("id") or 0)
        if sort_at is None or source not in {"ledger", "job_pointer"} or row_id <= 0:
            raise ValueError
        return sort_at, source, row_id
    except Exception as exc:  # malformed client cursor is a 400, never a 500
        raise RestorePreviewError(400, "invalid_cursor", "分页游标无效，请从第一页重新加载。") from exc


def _item_from_row(row: Any, library_id: int) -> dict[str, Any]:
    source = str(row.source or "")
    state = str(row.state or "")
    payload_len = int(row.payload_len or 0)
    has_payload = bool(row.has_payload)
    receipt_complete = bool(row.receipt_complete)
    preview_ready = bool(row.preview_ready)
    manifest_created_at = _iso(_parse_datetime(row.manifest_created_at))
    created_at = _iso(_parse_datetime(row.created_at))
    job_created_at = _iso(_parse_datetime(row.job_created_at))
    material = Material(
        source=source,
        generation_id=int(row.generation_id) if row.generation_id is not None else None,
        job_id=int(row.job_id or 0),
        generation=int(row.generation or 0),
        uuid=str(row.uuid or ""),
        sha256=str(row.sha256 or ""),
        size=int(row.size or 0),
        state=state,
        source_hash=str(row.source_hash or ""),
        manifest_created_at=_parse_datetime(row.manifest_created_at),
        created_at=_parse_datetime(row.created_at),
        job_created_at=_parse_datetime(row.job_created_at),
        job_status=str(row.job_status or ""),
        job_kind=str(row.job_kind or ""),
        has_payload=has_payload,
        receipt_complete=receipt_complete,
        is_current_pointer=bool(row.is_current_pointer),
        preview_ready=preview_ready,
        payload_bytes=payload_len,
        receipt={
            "state": "pointer_only" if source == "job_pointer" else state,
            "complete": receipt_complete,
            "message_id": int(row.message_id) if row.message_id is not None else None,
            "document_id": int(row.document_id) if row.document_id is not None else None,
            "peer_id": int(row.peer_id) if row.peer_id is not None else None,
            "document_dc_id": int(row.document_dc_id) if row.document_dc_id is not None else None,
            "document_size": int(row.document_size) if row.document_size is not None else None,
        },
    )
    item = _material_dict(material, checksum_state="unverified")
    item["payload_chars"] = payload_len
    item["verification_note"] = "列表不读取原文、不校验 SHA-256；预演时校验原文字节与记录是否一致。"
    item["filename"] = _safe_filename(material)
    # Keep these explicit for clients that prefer flat fields over Material.
    item["library_id"] = library_id
    item["manifest_created_at"] = manifest_created_at
    item["created_at"] = created_at
    item["job_created_at"] = job_created_at
    return item


def _reason(code: str, message: str, severity: str = "warning") -> dict[str, str]:
    return {"code": code, "message": message, "severity": severity}


def _chunks(values: list[Any], size: int) -> list[list[Any]]:
    return [values[index : index + size] for index in range(0, len(values), size)]


def _part_map(parts: tuple[importer.ImportPart, ...] | list[importer.ImportPart]) -> tuple[tuple[int, ...], ...]:
    return tuple(
        (
            int(part.idx),
            int(part.offset),
            int(part.length),
            int(part.message_id or 0),
            int(part.channel_id or 0),
            int(part.document_id or 0),
            int(part.document_dc_id or 0),
            int(part.document_size or 0),
            int(part.remote_account_id or 0),
        )
        for part in sorted(parts, key=lambda item: int(item.idx))
    )


def _diff_part_maps(
    manifest_map: tuple[tuple[int, ...], ...],
    local_map: tuple[tuple[int, ...], ...],
) -> tuple[list[str], list[str]]:
    """Return (hard_conflict_fields, missing_identity_fields)."""
    hard: set[str] = set()
    missing: set[str] = set()
    if len(manifest_map) != len(local_map):
        hard.add("part_count")
        return sorted(hard), sorted(missing)
    for manifest_part, local_part in zip(manifest_map, local_map, strict=True):
        for index, part_field in enumerate(PART_FIELDS):
            left = int(manifest_part[index] or 0)
            right = int(local_part[index] or 0)
            if left == right:
                continue
            if part_field in {"channel_id", "document_dc_id", "remote_account_id", "document_size"} and (
                left == 0 or right == 0
            ):
                missing.add(part_field)
            else:
                hard.add(part_field)
    return sorted(hard), sorted(missing)


async def _load_existing(
    session: AsyncSession,
    library_id: int,
    paths: list[str],
) -> list[importer.ExistingFile]:
    clean_paths = sorted({path for path in paths if path})
    if not clean_paths:
        return []
    rows: list[Any] = []
    for chunk in _chunks(clean_paths, MAX_EXISTING_CHUNK):
        result = await session.execute(
            select(
                LibraryFile.id,
                LibraryFile.rel_path,
                LibraryFile.size,
                LibraryFile.sha256,
                LibraryFile.status,
                LibraryFile.deleted_at,
                LibraryFile.version_uuid,
                LibraryFile.hash_provenance,
            ).where(
                LibraryFile.library_id == library_id,
                LibraryFile.rel_path.in_(chunk),
            )
        )
        rows.extend(result.all())
    if not rows:
        return []
    file_ids = [int(row.id) for row in rows]
    versions: dict[int, list[str]] = {}
    for chunk in _chunks(file_ids, MAX_EXISTING_CHUNK):
        for file_id, version_uuid in (
            await session.execute(
                select(LibraryFileVersion.file_id, LibraryFileVersion.version_uuid).where(
                    LibraryFileVersion.file_id.in_(chunk)
                )
            )
        ).all():
            versions.setdefault(int(file_id), []).append(str(version_uuid or ""))
    parts_by_file: dict[tuple[int, str], list[tuple[int, ...]]] = {}
    for chunk in _chunks(rows, MAX_EXISTING_CHUNK):
        chunk_ids = [int(row.id) for row in chunk]
        chunk_versions = sorted({str(row.version_uuid or "") for row in chunk})
        version_conditions = [LibraryPart.version_uuid.in_(chunk_versions)]
        for part in (
            await session.execute(
                select(
                    LibraryPart.file_id,
                    LibraryPart.version_uuid,
                    LibraryPart.idx,
                    LibraryPart.offset,
                    LibraryPart.length,
                    LibraryPart.message_id,
                    LibraryPart.channel_id,
                    LibraryPart.document_id,
                    LibraryPart.document_dc_id,
                    LibraryPart.document_size,
                    LibraryPart.remote_account_id,
                ).where(
                    LibraryPart.file_id.in_(chunk_ids),
                    or_(*version_conditions),
                )
            )
        ).all():
            parts_by_file.setdefault((int(part.file_id), str(part.version_uuid or "")), []).append(
                (
                    int(part.idx or 0),
                    int(part.offset or 0),
                    int(part.length or 0),
                    int(part.message_id or 0),
                    int(part.channel_id or 0),
                    int(part.document_id or 0),
                    int(part.document_dc_id or 0),
                    int(part.document_size or 0),
                    int(part.remote_account_id or 0),
                )
            )
    existing: list[importer.ExistingFile] = []
    for row in rows:
        version_uuid = str(row.version_uuid or "")
        # A file with a concrete current version must not borrow legacy
        # empty-UUID parts as evidence for that version.  Empty-UUID rows are
        # only selected for files whose current version is itself legacy/empty.
        selected = parts_by_file.get((int(row.id), version_uuid))
        existing.append(
            importer.ExistingFile(
                rel_path=str(row.rel_path or ""),
                size=int(row.size or 0),
                sha256=str(row.sha256 or ""),
                status=str(row.status or ""),
                deleted_at=row.deleted_at,
                version_uuid=version_uuid,
                hash_provenance=str(row.hash_provenance or ""),
                versions=tuple(versions.get(int(row.id), [])),
                part_map=tuple(sorted(selected or [])),
            )
        )
    return existing


def _existing_summary(rows: list[importer.ExistingFile]) -> dict[str, Any] | None:
    if not rows:
        return None
    live = [row for row in rows if row.deleted_at is None]
    first = live[0] if live else rows[0]
    return {
        "count": len(rows),
        "live_count": len(live),
        "file_id": None,
        "live": bool(live),
        "locatable": bool(live),
        "status": first.status,
        "deleted": first.deleted_at is not None,
        "version_uuid": first.version_uuid,
        "size": first.size,
        "sha256": first.sha256,
        "hash_provenance": first.hash_provenance,
        "versions": list(first.versions),
        "part_count": len(first.part_map),
    }


def _conflict_analysis(
    file: importer.ImportFile,
    rows: list[Any],
    versions: list[str],
    path: str,
    duplicate_paths: set[str],
) -> tuple[list[dict[str, str]], bool]:
    reasons: list[dict[str, str]] = []
    only_missing_identity = True
    if path in duplicate_paths:
        reasons.append(_reason("duplicate_path", "清单内同一逻辑路径出现多次；不会自动合并。"))
        only_missing_identity = False
    live = [row for row in rows if row.deleted_at is None]
    if len(rows) > 1 or len(live) > 1:
        reasons.append(_reason("multiple_local_rows", "本地存在多条同路径记录；需要先人工核对。"))
        only_missing_identity = False
    live_versions = {str(row.version_uuid or "") for row in live if row.version_uuid}
    if len(live_versions) > 1:
        reasons.append(_reason("multiple_local_versions", "本地存在多个当前版本 UUID；无法唯一绑定。"))
        only_missing_identity = False
    if file.version_uuid and live and live[0].version_uuid and file.version_uuid != live[0].version_uuid:
        reasons.append(_reason("version_mismatch", "清单版本 UUID 与本地当前版本 UUID 不一致。"))
        only_missing_identity = False
    if file.version_uuid and versions and file.version_uuid not in versions:
        reasons.append(_reason("version_not_in_local_versions", "清单版本 UUID 不在本地版本记录中。"))
        only_missing_identity = False
    if live:
        row = live[0]
        if int(row.size or 0) != int(file.size or 0):
            reasons.append(_reason("size_mismatch", "清单大小与本地当前记录不一致。"))
            only_missing_identity = False
        if file.sha256 and str(row.sha256 or "") != str(file.sha256):
            reasons.append(_reason("sha256_mismatch", "清单 SHA-256 与本地当前记录不一致。"))
            only_missing_identity = False
        manifest_map = _part_map(file.parts)
        if manifest_map and row.part_map and manifest_map != row.part_map:
            hard, missing = _diff_part_maps(manifest_map, row.part_map)
            if hard:
                reasons.append(
                    _reason(
                        "part_map_mismatch",
                        "分片映射不一致（" + ", ".join(hard) + "）。",
                    )
                )
                only_missing_identity = False
            if missing:
                reasons.append(
                    _reason(
                        "part_identity_incomplete",
                        "分片身份字段缺失（" + ", ".join(missing) + "）；需要补充证据。",
                    )
                )
    if not reasons:
        reasons.append(_reason("conflict_evidence", "本地记录与清单声明存在差异。"))
        only_missing_identity = False
    return reasons, only_missing_identity


def _classify_items(
    parsed: importer.ParsedImport,
    plan: dict[str, list[str]],
    existing_rows: list[tuple[importer.ExistingFile, int]],
    invalid_errors: list[str],
    duplicate_entries: int,
    raw_entries: int,
) -> tuple[list[dict[str, Any]], dict[str, int], list[dict[str, Any]], list[str]]:
    by_path: dict[str, list[tuple[importer.ExistingFile, int]]] = {}
    for row, file_id in existing_rows:
        by_path.setdefault(row.rel_path, []).append((row, file_id))
    parsed_by_path = {file.rel_path: file for file in parsed.files}
    duplicate_paths = set(parsed.duplicate_paths)
    tombstones = set(parsed.tombstones)
    plan_by_path: dict[str, str] = {}
    # A duplicate path is always a conflict even when plan_restore also sees
    # its first occurrence as an added row; keep one primary category per path.
    for category in ("conflicts", "deleted_markers", "missing", "unknown", "added", "unchanged"):
        for path in plan.get(category, []):
            plan_by_path.setdefault(path, category)
    items: list[dict[str, Any]] = []
    for path in sorted(plan_by_path):
        base_category = plan_by_path[path]
        file = parsed_by_path.get(path)
        local_pairs = by_path.get(path, [])
        local_rows = [row for row, _ in local_pairs]
        local_versions = sorted({v for row in local_rows for v in row.versions})
        reasons: list[dict[str, str]] = []
        category = base_category
        if file is None:
            if path in duplicate_paths:
                reasons.append(_reason("duplicate_path", "清单内同一逻辑路径出现多次；不会自动合并。"))
            if path in tombstones:
                reasons.append(_reason("manifest_tombstone", "清单将这条路径标记为删除；不会执行删除。"))
            if local_rows and all(row.deleted_at is not None for row in local_rows):
                reasons.append(_reason("local_deleted", "本地记录已是删除状态；仅作标记，不执行恢复或删除。"))
            if not reasons:
                reasons.append(_reason("manifest_entry", "清单条目没有可用的文件详情。"))
        else:
            if category == "conflicts":
                conflict_reasons, only_missing_identity = _conflict_analysis(
                    file, local_rows, local_versions, path, duplicate_paths
                )
                reasons.extend(conflict_reasons)
                if only_missing_identity and file.sha256:
                    category = "unknown"
            elif category == "unknown":
                if not file.sha256:
                    reasons.append(_reason("missing_sha256", "清单条目没有 SHA-256；无法证明与本地记录一致。"))
                if not file.version_uuid:
                    reasons.append(_reason("missing_version_uuid", "清单条目没有版本 UUID；无法唯一绑定本地版本。"))
                if any(not part.document_id for part in file.parts):
                    reasons.append(_reason("missing_part_document_id", "分片缺少远端文档 ID；映射证据不足。"))
                if local_rows and file.parts and not local_rows[0].part_map:
                    reasons.append(_reason("missing_local_part_map", "本地当前版本没有分片映射记录。"))
                if not reasons:
                    reasons.append(_reason("unknown_evidence", "现有材料不足以判断是否一致。"))
            elif category == "missing":
                if not file.parts:
                    reasons.append(_reason("no_parts", "清单条目没有分片映射。"))
                if int(file.size or 0) <= 0:
                    reasons.append(_reason("invalid_size", "清单条目大小无效。"))
                if any(int(part.message_id or 0) <= 0 for part in file.parts):
                    reasons.append(_reason("invalid_part_message_id", "分片缺少有效消息 ID。"))
                if not reasons:
                    reasons.append(_reason("missing_evidence", "清单条目缺少可比较的分片/大小证据。"))
            elif category == "added":
                reasons.append(_reason("no_local_row", "本地没有同逻辑路径记录；仅为可能新增索引。"))
            elif category == "unchanged":
                reasons.append(
                    _reason("comparable_fields_match", "清单与本地记录的可比较字段一致；不等于媒体字节已验证。", "info")
                )
            elif category == "deleted_markers":
                if path in tombstones:
                    reasons.append(_reason("manifest_tombstone", "清单将这条路径标记为删除；不会执行删除。"))
                if local_rows and all(row.deleted_at is not None for row in local_rows):
                    reasons.append(_reason("local_deleted", "本地记录已是删除状态；仅作标记。"))
                if not reasons:
                    reasons.append(_reason("deleted_marker", "这条路径按删除标记处理。"))
            if category in {"added", "unchanged"} and not file.sha256:
                category = "unknown"
                reasons.append(_reason("missing_sha256", "清单条目没有 SHA-256；无法证明可新增或一致。"))
            if category in {"added", "unchanged"} and not file.version_uuid:
                category = "unknown"
                reasons.append(_reason("missing_version_uuid", "清单条目没有版本 UUID；无法唯一绑定本地版本。"))
            if category == "unchanged" and local_rows and not local_rows[0].version_uuid:
                category = "unknown"
                reasons.append(_reason("local_version_uuid_missing", "本地当前记录没有版本 UUID；无法证明同代一致。"))
            if category in {"added", "unchanged"} and file.hash_provenance not in {"", "original_local_bound"}:
                reasons.append(
                    _reason(
                        "hash_provenance_unverified",
                        f"清单声明的 hash 来源为 {file.hash_provenance}；仅使用记录值比较，未验证媒体字节。",
                        "info",
                    )
                )
        first_row = local_rows[0] if local_rows else None
        first_file_id = local_pairs[0][1] if local_pairs else None
        existing_summary = _existing_summary(local_rows) if local_rows else None
        if existing_summary is not None:
            existing_summary["file_id"] = first_file_id
        items.append(
            {
                "rel_path": path,
                "category": category,
                "reasons": reasons,
                "size": int(file.size) if file is not None else int(first_row.size if first_row else 0),
                "sha256": str(file.sha256) if file is not None else str(first_row.sha256 if first_row else ""),
                "version_uuid": str(file.version_uuid)
                if file is not None
                else str(first_row.version_uuid if first_row else ""),
                "part_count": len(file.parts) if file is not None else 0,
                "hash_provenance": str(file.hash_provenance)
                if file is not None
                else str(first_row.hash_provenance if first_row else ""),
                "hash_verified": False,
                "existing": existing_summary,
            }
        )
    counts = {category: 0 for category in CATEGORY_ORDER}
    for item in items:
        counts[item["category"]] = counts.get(item["category"], 0) + 1
    invalid_items: list[dict[str, Any]] = []
    for message in invalid_errors:
        rel_path: str | None = None
        text = message
        if message.startswith("file #"):
            text = message
        elif ": " in message:
            prefix, rest = message.split(": ", 1)
            if not prefix.startswith("manifest "):
                rel_path = prefix
                text = rest
        invalid_items.append({"rel_path": rel_path, "message": text[:MAX_ERROR_CHARS]})
    summary = {
        "entries": raw_entries,
        "classified": len(items),
        "added": counts["added"],
        "conflicts": counts["conflicts"],
        "deleted_markers": counts["deleted_markers"],
        "unknown": counts["unknown"],
        "missing": counts["missing"],
        "unchanged": counts["unchanged"],
        "invalid": len(invalid_errors),
        "duplicate_entries": duplicate_entries,
    }
    return items, summary, invalid_items, list(parsed.duplicate_paths)


def _parser_error_text(message: str) -> str:
    return message[:MAX_ERROR_CHARS]


async def _resolve_ledger(
    session: AsyncSession, library_id: int, identity: MaterialIdentity
) -> tuple[Material, Library, LibraryJob]:
    if identity.generation_id is None or identity.generation_id <= 0:
        raise RestorePreviewError(422, "generation_required", "账本来源必须指定 generation_id。")
    payload_len = _payload_byte_length_expr(session, LibraryManifestGeneration.payload)
    row = (
        await session.execute(
            select(
                LibraryManifestGeneration,
                LibraryJob,
                payload_len.label("payload_bytes"),
            )
            .join(LibraryJob, LibraryJob.id == LibraryManifestGeneration.job_id)
            .where(
                LibraryManifestGeneration.id == identity.generation_id,
                LibraryJob.library_id == library_id,
            )
            .options(
                defer(LibraryManifestGeneration.payload),
                defer(LibraryJob.manifest_payload),
            )
        )
    ).first()
    if row is None:
        raise RestorePreviewError(404, "material_not_found", "该媒体库中找不到指定的 Manifest generation。")
    gen, job, payload_bytes = row
    if identity.job_id is not None and identity.job_id != gen.job_id:
        raise RestorePreviewError(409, "material_scope_mismatch", "任务 ID 与该 generation 不匹配。")
    if identity.generation is not None and identity.generation != gen.generation:
        raise RestorePreviewError(409, "material_scope_mismatch", "generation 编号与该账本记录不匹配。")
    if identity.expected_uuid and normalize_uuid(identity.expected_uuid) != normalize_uuid(gen.uuid):
        raise RestorePreviewError(409, "material_changed", "Manifest UUID 已变化，请重新选择 generation。")
    if identity.expected_sha256 and identity.expected_sha256.lower() != str(gen.sha256 or "").lower():
        raise RestorePreviewError(409, "material_changed", "Manifest SHA-256 已变化，请重新选择 generation。")
    library = await session.get(Library, library_id)
    if library is None:
        raise RestorePreviewError(404, "library_not_found", "媒体库不存在。")
    return _ledger_material(gen, job, payload_bytes=int(payload_bytes or 0)), library, job


async def _resolve_pointer(
    session: AsyncSession, library_id: int, identity: MaterialIdentity
) -> tuple[Material, Library, LibraryJob]:
    if identity.job_id is None or identity.job_id <= 0 or identity.generation is None or identity.generation <= 0:
        raise RestorePreviewError(422, "job_required", "历史任务指针来源必须指定 job_id 与 generation。")
    payload_len = _payload_byte_length_expr(session, LibraryJob.manifest_payload)
    row = (
        await session.execute(
            select(LibraryJob, payload_len.label("payload_bytes"))
            .where(LibraryJob.id == identity.job_id)
            .options(defer(LibraryJob.manifest_payload))
        )
    ).first()
    job = row[0] if row is not None else None
    payload_bytes = int(row[1] or 0) if row is not None else 0
    if job is None or int(job.library_id) != library_id:
        raise RestorePreviewError(404, "material_not_found", "该媒体库中找不到指定的任务。")
    # A durable ledger row always wins over a mutable task pointer, even if
    # that pointer has since moved.  Callers must use the ledger source for
    # this generation rather than treating the stale pointer as authoritative.
    ledger_exists = await session.scalar(
        select(func.count())
        .select_from(LibraryManifestGeneration)
        .where(
            LibraryManifestGeneration.job_id == job.id,
            LibraryManifestGeneration.generation == identity.generation,
        )
    )
    if ledger_exists:
        raise RestorePreviewError(409, "ledger_available", "该 generation 已有账本记录，请改用账本来源。")
    if int(job.manifest_generation or 0) != identity.generation:
        raise RestorePreviewError(409, "material_changed", "任务当前 Manifest 指针已移动，请重新选择 generation。")
    if identity.expected_uuid and normalize_uuid(identity.expected_uuid) != normalize_uuid(job.manifest_uuid):
        raise RestorePreviewError(409, "material_changed", "Manifest UUID 已变化，请重新选择 generation。")
    if identity.expected_sha256 and identity.expected_sha256.lower() != str(job.manifest_sha256 or "").lower():
        raise RestorePreviewError(409, "material_changed", "Manifest SHA-256 已变化，请重新选择 generation。")
    library = await session.get(Library, library_id)
    if library is None:
        raise RestorePreviewError(404, "library_not_found", "媒体库不存在。")
    return _pointer_material(job, payload_bytes=payload_bytes), library, job


def _payload_byte_length_expr(session: AsyncSession, column: Any) -> Any:
    """SQL expression for the payload's UTF-8 byte length, without loading it.

    SQLite stores TEXT in the database encoding; casting to BLOB gives its
    byte length.  PostgreSQL TEXT needs octet_length (character length would
    undercount non-ASCII manifests).
    """
    bind = session.get_bind()
    dialect = getattr(getattr(bind, "dialect", None), "name", "")
    if dialect == "postgresql":
        return func.coalesce(func.octet_length(column), 0)
    return func.coalesce(func.length(cast(column, LargeBinary)), 0)


def _envelope_expected(
    material: Material, library: Any, job: Any
) -> EnvelopeExpected:
    return EnvelopeExpected(
        library_id=int(library.id),
        job_id=int(job.id),
        generation=int(material.generation),
        manifest_uuid=str(material.uuid or ""),
        created_at=_parse_datetime(material.manifest_created_at),
        account_id=int(library.account_id or 0),
        channel_id=int(library.channel_id or 0),
        size=int(material.size or 0),
        sha256=str(material.sha256 or ""),
    )


def _raise_manifest_too_large(material: Material, library: Any, job: Any) -> None:
    expected = _envelope_expected(material, library, job)
    raise RestorePreviewError(
        413,
        "manifest_too_large",
        f"原始 Manifest 超过 {MAX_MANIFEST_BYTES // (1024 * 1024)} MiB 上限。",
        verification=base_verification(None, expected),
    )


async def _load_ledger_payload(
    session: AsyncSession,
    library_id: int,
    library: Library,
    job: LibraryJob,
    material: Material,
) -> str:
    payload_len = _payload_byte_length_expr(session, LibraryManifestGeneration.payload)
    payload = (
        await session.execute(
            select(LibraryManifestGeneration.payload).where(
                LibraryManifestGeneration.id == material.generation_id,
                LibraryManifestGeneration.job_id == material.job_id,
                LibraryManifestGeneration.generation == material.generation,
                LibraryManifestGeneration.uuid == material.uuid,
                LibraryManifestGeneration.sha256 == material.sha256,
                payload_len <= MAX_MANIFEST_BYTES,
            )
        )
    ).scalar_one_or_none()
    if payload is not None:
        return str(payload)
    meta = (
        await session.execute(
            select(payload_len.label("payload_bytes")).where(
                LibraryManifestGeneration.id == material.generation_id
            )
        )
    ).first()
    if meta is None:
        raise RestorePreviewError(404, "material_not_found", "该媒体库中找不到指定的 Manifest generation。")
    if int(meta.payload_bytes or 0) > MAX_MANIFEST_BYTES:
        _raise_manifest_too_large(material, library, job)
    raise RestorePreviewError(409, "material_changed", "Manifest 原文已变化，请重新加载。")


async def _load_pointer_payload(
    session: AsyncSession,
    library_id: int,
    library: Library,
    job: LibraryJob,
    material: Material,
) -> str:
    payload_len = _payload_byte_length_expr(session, LibraryJob.manifest_payload)
    payload = (
        await session.execute(
            select(LibraryJob.manifest_payload).where(
                LibraryJob.id == material.job_id,
                LibraryJob.library_id == library_id,
                LibraryJob.manifest_generation == material.generation,
                LibraryJob.manifest_uuid == material.uuid,
                LibraryJob.manifest_sha256 == material.sha256,
                payload_len <= MAX_MANIFEST_BYTES,
            )
        )
    ).scalar_one_or_none()
    if payload is not None:
        return str(payload)
    meta = (
        await session.execute(
            select(payload_len.label("payload_bytes"), LibraryJob.library_id).where(
                LibraryJob.id == material.job_id
            )
        )
    ).first()
    if meta is None or int(meta.library_id or 0) != library_id:
        raise RestorePreviewError(404, "material_not_found", "该媒体库中找不到指定的任务。")
    if int(meta.payload_bytes or 0) > MAX_MANIFEST_BYTES:
        _raise_manifest_too_large(material, library, job)
    raise RestorePreviewError(409, "material_changed", "Manifest 原文已变化，请重新加载。")


async def load_material(
    session: AsyncSession,
    library_id: int,
    identity: MaterialIdentity,
) -> tuple[Material, Library, LibraryJob]:
    if identity.source not in {"ledger", "job_pointer"}:
        raise RestorePreviewError(422, "invalid_source", "source 只能是 ledger 或 job_pointer。")
    if identity.source == "ledger":
        material, library, job = await _resolve_ledger(session, library_id, identity)
    else:
        material, library, job = await _resolve_pointer(session, library_id, identity)
    if not material.preview_ready:
        raise RestorePreviewError(
            422,
            "material_incomplete",
            "该 Manifest 记录缺少原文或 SHA-256/大小/UUID/generation 元数据，不能生成预演报告。",
        )
    if int(library.account_id or 0) <= 0 or int(library.channel_id or 0) <= 0:
        raise RestorePreviewError(422, "scope_incomplete", "媒体库缺少账号或频道绑定，无法校验清单范围。")
    # Size is checked from scoped metadata before any payload is loaded.  A
    # row whose stored payload is already over the contract limit never gets
    # pulled into Python memory just to discover it is too large.
    if (
        material.size > MAX_MANIFEST_BYTES
        or int(material.payload_bytes or 0) > MAX_MANIFEST_BYTES
    ):
        _raise_manifest_too_large(material, library, job)
    lease = _CURRENT_PREVIEW_LEASE.get()
    if lease is not None:
        payload_bytes = int(material.payload_bytes or 0)
        if not payload_bytes and material.payload:
            payload_bytes = len(material.payload.encode("utf-8", errors="surrogatepass"))
        await lease.ensure_reservation(
            _preview_retained_estimate(payload_bytes, lease.configured_reserve)
        )
    if material.source == "ledger":
        payload = await _load_ledger_payload(
            session, library_id, library, job, material
        )
    else:
        payload = await _load_pointer_payload(
            session, library_id, library, job, material
        )
    material = replace(material, payload=payload)
    return material, library, job


def _native_metadata(module: Any) -> dict[str, Any]:
    metadata: dict[str, Any] = {}
    info = getattr(module, "native_info", None)
    if callable(info):
        try:
            value = info()
        except ManifestContractError:
            raise
        except Exception:  # pragma: no cover - defensive against a broken wheel
            value = None
        if isinstance(value, dict):
            metadata.update({str(key): item for key, item in value.items()})
    metadata.setdefault("module", getattr(module, "NATIVE_MODULE", "tgcopy_manifest_native"))
    metadata.setdefault("abi", getattr(module, "NATIVE_ABI", "abi3-py312"))
    metadata.setdefault("implementation", "rust")
    if "contract_version" not in metadata:
        metadata["contract_version"] = getattr(module, "CONTRACT_VERSION", None)
    if "core_version" not in metadata:
        metadata["core_version"] = "unknown"
    return metadata


def _same_field(mapping: dict[str, Any], key: str, wanted: Any) -> bool:
    if key not in mapping:
        return False
    try:
        return strict_json_equal(mapping[key], wanted)
    except StrictJsonError:
        return False


def _audit_native_result(
    raw: bytes,
    expected: EnvelopeExpected,
    verification: Any,
    data: Any,
    *,
    max_files: int,
    max_parts: int,
    reference: tuple[dict[str, Any], dict[str, Any]] | None = None,
) -> list[str]:
    """Independently check native evidence against the raw bytes and scope.

    Native code is allowed to do the parsing, but its return value is never
    trusted blindly: every security-relevant field is recomputed or checked
    here, and the returned data must equal the strict Python JSON parse.
    Comparisons are type-sensitive: ``1``, ``1.0`` and ``True`` are different
    values, and a missing key is distinct from ``None``.
    """
    if type(verification) is not dict:
        return ["verification_type"]
    if type(data) is not dict:
        return ["data_type"]
    try:
        validate_strict_json_value(verification)
        validate_strict_json_value(data)
        validate_verification_evidence(verification, allow_scope_errors=False)
    except StrictJsonError as exc:
        return [f"json:{exc.category}"]
    problems: list[str] = []
    digest = hashlib.sha256(raw).hexdigest()
    expected_fields = {
        "checksum": "verified",
        "bytes_verified": True,
        "hash_state": "verified",
        "size_ok": True,
        "sha256_ok": True,
        "computed_size": len(raw),
        "computed_sha256": digest,
        "recorded_size": expected.size,
        "recorded_sha256": expected.sha256,
        "encoding": "utf-8",
    }
    for expected_key, wanted in expected_fields.items():
        if not _same_field(verification, expected_key, wanted):
            problems.append(expected_key)
    if not _same_field(verification, "format", data.get("format")):
        problems.append("format")
    for verification_key, data_key in (
        ("manifest_uuid", "manifest_uuid"),
        ("manifest_generation", "generation"),
        ("manifest_library_id", "library_id"),
        ("manifest_job_id", "job_id"),
    ):
        if data_key not in data or not _same_field(verification, verification_key, data[data_key]):
            problems.append(verification_key)
    if verification.get("scope_ok") is not True:
        problems.append("scope_ok")
    scope = verification.get("scope")
    if type(scope) is not dict:
        problems.append("scope")
    else:
        if set(scope) != {"library_id", "account_id", "channel_id", "job_library_id", "evidence"}:
            problems.append("scope.keys")
        for key, wanted in (
            ("library_id", expected.library_id),
            ("account_id", expected.account_id),
            ("channel_id", expected.channel_id),
            ("job_library_id", expected.library_id),
        ):
            if not _same_field(scope, key, wanted):
                problems.append(f"scope.{key}")
        evidence = scope.get("evidence")
        if type(evidence) is not dict:
            problems.append("scope.evidence")
        else:
            expected_evidence_keys = {
                "library_id",
                "job_id",
                "manifest_uuid",
                "generation",
                "created_at",
                "account_id",
                "channel_id",
            }
            if set(evidence) != expected_evidence_keys:
                problems.append("scope.evidence.keys")
            for key in sorted(expected_evidence_keys):
                if key not in evidence or type(evidence[key]) is not str:
                    problems.append(f"scope.evidence.{key}")
                elif evidence[key] not in ACCEPTED_SCOPE_EVIDENCE:
                    problems.append(f"scope.evidence.{key}")
    files = data.get("files")
    if type(files) is not list:
        problems.append("files")
    else:
        if len(files) > max_files:
            problems.append("files.limit")
        raw_parts = 0
        for entry in files:
            if type(entry) is not dict or type(entry.get("parts")) is not list:
                problems.append("files.entry")
                continue
            raw_parts += len(entry["parts"])
        if raw_parts > max_parts:
            problems.append("parts.limit")
        if not _same_field(verification, "raw_entries", len(files)):
            problems.append("raw_entries")
        if not _same_field(verification, "raw_parts", raw_parts):
            problems.append("raw_parts")
    for zero_field in (
        "parsed_files",
        "tombstones",
        "duplicate_entries",
        "invalid_entries",
        "parser_errors_total",
    ):
        if not _same_field(verification, zero_field, 0):
            problems.append(zero_field)
    if verification.get("counts_consistent") is not False:
        problems.append("counts_consistent")
    if reference is None:
        try:
            reference_verification, reference_data = validate_envelope(
                raw,
                expected,
                max_bytes=MAX_MANIFEST_BYTES,
                max_files=max_files,
                max_parts=max_parts,
            )
        except ManifestContractError:
            problems.append("reference_contract")
            return problems
    else:
        reference_verification, reference_data = reference
    try:
        validate_strict_json_value(reference_verification)
        validate_strict_json_value(reference_data)
    except StrictJsonError:
        problems.append("reference_json")
        return problems
    if set(reference_verification) != set(verification):
        problems.append("verification.keys")
    for shared_key in sorted(set(reference_verification) & set(verification)):
        if not strict_json_equal(reference_verification[shared_key], verification[shared_key]):
            problems.append(shared_key)
    if not strict_json_equal(reference_data, data):
        problems.append("data")
    return problems


def _shadow_mismatches(
    python_verification: dict[str, Any],
    python_data: dict[str, Any],
    native_verification: dict[str, Any],
    native_data: dict[str, Any],
) -> tuple[list[str], list[str]]:
    try:
        validate_strict_json_value(python_verification)
        validate_strict_json_value(python_data)
        validate_strict_json_value(native_verification)
        validate_strict_json_value(native_data)
    except StrictJsonError:
        return [], ["json"]
    fields = sorted(set(python_verification) | set(native_verification))
    mismatches = [
        field
        for field in fields
        if field not in python_verification
        or field not in native_verification
        or not strict_json_equal(python_verification[field], native_verification[field])
    ]
    if not strict_json_equal(python_data, native_data):
        mismatches.append("data")
    return fields, mismatches


def _verify_manifest_bytes(
    material: Material,
    library: _PreviewLibrary,
    job: _PreviewJob,
) -> tuple[bytes, dict[str, Any], dict[str, Any], importer.ParsedImport | None]:
    payload = str(material.payload or "")
    expected = _envelope_expected(material, library, job)
    # Reject obviously oversized material before encoding or hashing it.  The
    # length in characters is always <= the UTF-8 byte length, so this is a
    # sound early guard as well as a cheap one.  The recorded DB byte length
    # (when present) is also checked before the payload was ever loaded.
    if (
        material.size > MAX_MANIFEST_BYTES
        or int(material.payload_bytes or 0) > MAX_MANIFEST_BYTES
        or len(payload) > MAX_MANIFEST_BYTES
    ):
        _raise_manifest_too_large(material, library, job)
    try:
        raw = payload.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise RestorePreviewError(
            422,
            "invalid_utf8",
            "Manifest 原文不是有效的 UTF-8。",
            verification=base_verification(None, expected),
        ) from exc
    engine = get_settings().restore_manifest_engine

    def map_contract_error(exc: ManifestContractError) -> RestorePreviewError:
        return RestorePreviewError(
            exc.status_code,
            exc.code,
            exc.message,
            verification=exc.verification,
        )

    def map_native_error(exc: Exception, fallback: dict[str, Any]) -> RestorePreviewError:
        # A native binding may raise the same structured contract error shape.
        # Keep the business protocol independent from exception text, and do
        # not accept bool/range-invalid statuses or malformed evidence.
        code = getattr(exc, "code", None)
        status = getattr(exc, "status_code", None)
        message = getattr(exc, "message", None)
        evidence = getattr(exc, "verification", None)
        allowed_status = {**MANIFEST_ERROR_STATUS, "manifest_engine_failed": 503}
        if (
            type(code) is str
            and code in allowed_status
            and type(status) is int
            and status == allowed_status[code]
            and type(message) is str
            and len(message) <= 4096
            and type(evidence) is dict
        ):
            try:
                validate_strict_json_value(evidence)
                validate_verification_evidence(evidence, allow_scope_errors=True)
            except StrictJsonError:
                pass
            else:
                return RestorePreviewError(status, code, message, verification=evidence)
        detail = getattr(exc, "detail", None)
        if (
            type(detail) is dict
            and type(detail.get("code")) is str
            and type(detail.get("message")) is str
            and len(detail["message"]) <= 4096
        ):
            return RestorePreviewError(
                503,
                detail["code"],
                detail["message"],
                verification=fallback,
            )
        return RestorePreviewError(
            503,
            "manifest_engine_failed",
            "native manifest 核心校验失败，已拒绝回退。",
            verification=fallback,
        )

    if engine in {"shadow", "rust"}:
        # The native manifest core is an optional wheel.  When it is not
        # installed we refuse the request instead of silently falling back:
        # operators who selected shadow/rust asked for the native guarantees.
        try:
            from app.library import manifest_native  # type: ignore[attr-defined]
        except Exception as exc:  # pragma: no cover - depends on optional wheel
            raise RestorePreviewError(
                503,
                "manifest_engine_unavailable",
                f"RESTORE_MANIFEST_ENGINE={engine} 需要 native manifest 核心；当前不可用，已拒绝回退。",
                verification=base_verification(raw, expected),
            ) from exc
        validate_native = getattr(manifest_native, "validate_envelope", None)
        if validate_native is None:  # pragma: no cover - depends on optional wheel
            raise RestorePreviewError(
                503,
                "manifest_engine_unavailable",
                f"RESTORE_MANIFEST_ENGINE={engine} 的 native manifest 核心缺少 validate_envelope。",
                verification=base_verification(raw, expected),
            )
        try:
            metadata = _native_metadata(manifest_native)
        except ManifestContractError as exc:
            raise map_contract_error(exc) from exc
        if engine == "shadow":
            # Python remains the authority in shadow mode.  Reject malformed
            # input through the reference contract before asking native code
            # to validate it, so a malformed row returns its real 4xx error.
            try:
                verification, data = validate_envelope(
                    raw,
                    expected,
                    max_bytes=MAX_MANIFEST_BYTES,
                    max_files=MAX_MANIFEST_FILES,
                    max_parts=MAX_MANIFEST_PARTS,
                )
            except ManifestContractError as exc:
                raise map_contract_error(exc) from exc
            shadow: dict[str, Any] = {
                "engine": "shadow",
                "native_available": True,
                "agreement": False,
                "compared_fields": [],
                "mismatch_fields": [],
                **metadata,
            }
            try:
                native_result = validate_native(
                    raw,
                    expected,
                    max_bytes=MAX_MANIFEST_BYTES,
                    max_files=MAX_MANIFEST_FILES,
                    max_parts=MAX_MANIFEST_PARTS,
                )
            except Exception as exc:  # pragma: no cover - depends on optional wheel
                shadow["mismatch_fields"] = ["native_error"]
                shadow["native_error"] = type(exc).__name__
                verification["engine"] = "python"
                verification["shadow"] = shadow
                raise RestorePreviewError(
                    500,
                    "manifest_engine_mismatch",
                    "native manifest 核心拒绝了 Python 参考合同接受的输入，已拒绝生成预演报告。",
                    verification=verification,
                ) from exc
            try:
                native_verification, native_data = native_result
            except (TypeError, ValueError) as exc:
                shadow["mismatch_fields"] = ["native_result"]
                verification["engine"] = "python"
                verification["shadow"] = shadow
                raise RestorePreviewError(
                    500,
                    "manifest_engine_mismatch",
                    "native manifest 核心返回了无效结果，已拒绝生成预演报告。",
                    verification=verification,
                ) from exc
            if not isinstance(native_verification, dict) or not isinstance(native_data, dict):
                shadow["mismatch_fields"] = ["native_result"]
            else:
                audit_problems = _audit_native_result(
                    raw,
                    expected,
                    native_verification,
                    native_data,
                    max_files=MAX_MANIFEST_FILES,
                    max_parts=MAX_MANIFEST_PARTS,
                    reference=(verification, data),
                )
                compared_fields, mismatches = _shadow_mismatches(verification, data, native_verification, native_data)
                mismatches.extend(f"audit.{problem}" for problem in audit_problems)
                shadow["compared_fields"] = compared_fields
                shadow["mismatch_fields"] = mismatches
                shadow["agreement"] = not mismatches
            verification["engine"] = "python"
            verification["shadow"] = shadow
            if not shadow["agreement"]:
                raise RestorePreviewError(
                    500,
                    "manifest_engine_mismatch",
                    "Python 与 native manifest 核心结果不一致，已拒绝生成预演报告。",
                    verification=verification,
                )
        else:
            try:
                native_result = validate_native(
                    raw,
                    expected,
                    max_bytes=MAX_MANIFEST_BYTES,
                    max_files=MAX_MANIFEST_FILES,
                    max_parts=MAX_MANIFEST_PARTS,
                )
            except Exception as exc:  # pragma: no cover - depends on optional wheel
                raise map_native_error(exc, base_verification(raw, expected)) from exc
            try:
                verification, data = native_result
            except (TypeError, ValueError) as exc:
                raise RestorePreviewError(
                    503,
                    "manifest_engine_failed",
                    "native manifest 核心返回了无效结果。",
                    verification=base_verification(raw, expected),
                ) from exc
            if not isinstance(verification, dict) or not isinstance(data, dict):
                raise RestorePreviewError(
                    503,
                    "manifest_engine_failed",
                    "native manifest 核心返回了无效结果。",
                    verification=base_verification(raw, expected),
                )
            audit_problems = _audit_native_result(
                raw,
                expected,
                verification,
                data,
                max_files=MAX_MANIFEST_FILES,
                max_parts=MAX_MANIFEST_PARTS,
            )
            if audit_problems:
                verification["engine"] = "rust"
                verification["native"] = metadata
                raise RestorePreviewError(
                    500,
                    "manifest_engine_mismatch",
                    "native manifest 核心返回的验证证据与原始字节或范围不一致，已拒绝生成预演报告。",
                    verification=verification,
                    mismatches=audit_problems,
                )
            verification["engine"] = "rust"
            verification["native"] = metadata
    else:
        try:
            verification, data = validate_envelope(
                raw,
                expected,
                max_bytes=MAX_MANIFEST_BYTES,
                max_files=MAX_MANIFEST_FILES,
                max_parts=MAX_MANIFEST_PARTS,
            )
            verification["engine"] = "python"
        except ManifestContractError as exc:
            raise map_contract_error(exc) from exc
    files = data["files"]
    try:
        parsed = importer.parse_manifest(raw, max_files=MAX_MANIFEST_FILES)
    except importer.ImportError as exc:
        raise RestorePreviewError(
            422,
            "invalid_manifest",
            f"Manifest 解析失败：{exc}",
            verification=verification,
        ) from exc
    if (
        normalize_uuid(parsed.manifest_uuid) != normalize_uuid(material.uuid)
        or parsed.generation != material.generation
        or parsed.library_id != int(library.id)
    ):
        raise RestorePreviewError(
            422,
            "scope_mismatch",
            "Manifest 解析后的 library_id/UUID/generation 与记录不一致。",
            verification=verification,
        )
    total_parts = sum(len(file.parts) for file in parsed.files)
    if total_parts > MAX_MANIFEST_PARTS:
        raise RestorePreviewError(
            422,
            "manifest_too_many_parts",
            f"Manifest 分片总数 {total_parts} 超过 {MAX_MANIFEST_PARTS} 个预演上限。",
            verification=verification,
        )
    duplicate_errors = sum(1 for error in parsed.errors if error.endswith(": duplicate path in manifest"))
    invalid_errors = [error for error in parsed.errors if not error.endswith(": duplicate path in manifest")]
    raw_entries = len(files)
    counts_total = len(parsed.files) + len(parsed.tombstones) + duplicate_errors + len(invalid_errors)
    verification.update(
        {
            "checksum": "verified",
            "bytes_verified": True,
            "raw_entries": raw_entries,
            "parsed_files": len(parsed.files),
            "tombstones": len(parsed.tombstones),
            "duplicate_entries": duplicate_errors,
            "invalid_entries": len(invalid_errors),
            "parser_errors_total": len(parsed.errors),
            "counts_consistent": counts_total == raw_entries,
            "total_parts": total_parts,
        }
    )
    parsed.raw_errors = list(parsed.errors)  # type: ignore[attr-defined]
    parsed.invalid_errors = invalid_errors  # type: ignore[attr-defined]
    parsed.duplicate_errors = duplicate_errors  # type: ignore[attr-defined]
    return (
        raw,
        verification,
        {
            "data": data,
            "scope_errors": list(verification.get("scope_errors", []) or []),
        },
        parsed,
    )


def _preview_paths(parsed: importer.ParsedImport) -> list[str]:
    parsed_files = list(parsed.files)
    tombstones = list(parsed.tombstones)
    duplicate_paths = list(parsed.duplicate_paths)
    return sorted(
        {
            *[file.rel_path for file in parsed_files],
            *tombstones,
            *duplicate_paths,
        }
    )


def _build_preview_report(
    material: Material,
    library: _PreviewLibrary,
    verification: dict[str, Any],
    parsed: importer.ParsedImport,
    existing: list[importer.ExistingFile],
    file_ids_by_path: dict[str, int],
) -> dict[str, Any]:
    parsed_files = list(parsed.files)
    tombstones = list(parsed.tombstones)
    duplicate_paths = list(parsed.duplicate_paths)
    errors = list(parsed.errors)
    duplicate_errors = int(getattr(parsed, "duplicate_errors", 0) or 0)
    invalid_errors = list(getattr(parsed, "invalid_errors", []) or [])
    existing_rows: list[tuple[importer.ExistingFile, int]] = []
    for row in existing:
        existing_rows.append((row, file_ids_by_path.get(row.rel_path, 0)))
    plan = importer.plan_restore(
        parsed_files,
        existing,
        duplicate_paths=duplicate_paths,
        tombstones=tombstones,
    ).as_dict()
    items, summary, invalid_items, duplicate_list = _classify_items(
        parsed,
        plan,
        existing_rows,
        invalid_errors,
        duplicate_errors,
        int(verification["raw_entries"]),
    )
    summary["parser_errors"] = len(errors)
    summary["parser_errors_returned"] = min(len(errors), MAX_ERRORS_RETURNED)
    summary["counts_consistent"] = bool(verification["counts_consistent"])
    parser_errors = [_parser_error_text(error) for error in errors[:MAX_ERRORS_RETURNED]]
    limitations = [
        "本预演只读取所选媒体库与所选 Manifest 的本地记录；不访问 Telegram、不读取媒体字节、不修改任何表。",
        "仅比较清单中出现的路径；未出现在清单中的现有文件不参与删除或冲突判断。",
        "sent 状态仅表示本地发送回执，不代表远端消息仍然存在或可下载。",
        "清单与本地记录的 SHA-256/大小来自本地账本或任务指针；除本次原文完整性校验外，未重新校验媒体分片或远端文档。",
        "hash_provenance 为未验证/未知的条目不会被视为已验证的媒体字节。",
        "重复路径按 conflicts 处理，主分类只计一次；无效条目单列，不参与六类主分类。",
    ]
    if material.source == "job_pointer":
        limitations.append("历史任务指针不是不可变账本；任务指针移动后可能无法再次复现。")
    if material.source == "ledger" and material.state != "sent":
        limitations.append("该账本行状态不是 sent，仅代表本地记录。")
    if errors:
        limitations.append("清单中存在解析错误或无效条目，详见 parser_errors。")
    if not verification["counts_consistent"]:
        limitations.append("原始条目数与解析/无效/重复计数不一致，请人工核对清单。")
    empty_manifest = int(verification["raw_entries"]) == 0
    if not verification["scope_ok"]:
        limitations.append("清单范围证据不完整或未全部由原文直接确认，不能视为 clean。")
    if empty_manifest:
        limitations.append("清单为空；不能表述为全库恢复无差异。")
    has_differences = any(
        summary.get(key, 0) for key in ("added", "conflicts", "deleted_markers", "unknown", "missing")
    )
    result = (
        "clean"
        if (
            not has_differences
            and summary["invalid"] == 0
            and not errors
            and bool(verification["scope_ok"])
            and bool(verification["counts_consistent"])
            and not empty_manifest
        )
        else "review"
    )
    report = {
        "report_version": 1,
        "generated_at": utc_iso(now()),
        "result": result,
        "library": {
            "id": int(library.id),
            "name": str(library.name or ""),
            "account_id": int(library.account_id or 0),
            "channel_id": int(library.channel_id or 0),
        },
        "material": _material_dict(material, checksum_state="verified"),
        "verification": verification,
        "summary": summary,
        "items": items,
        "invalid_items": invalid_items[:MAX_ERRORS_RETURNED],
        "parser_errors": parser_errors,
        "parser_errors_truncated": max(0, len(errors) - len(parser_errors)),
        "duplicate_paths": duplicate_list,
        "limitations": limitations,
    }
    report["material"]["filename"] = _safe_filename(material)
    report["material"]["payload_bytes"] = int(verification["computed_size"])
    return report


@asynccontextmanager
async def _restore_deadline():
    """Overall request deadline shared by preview, raw download, and report.

    Only expiry of this context's own timeout maps to the stable 503 busy
    response.  A TimeoutError raised by an inner component is re-raised so a
    real internal failure is never mislabeled as capacity pressure.
    """
    settings = get_settings()
    total_timeout = float(
        getattr(settings, "restore_preview_total_timeout", 60.0) or 60.0
    )
    if total_timeout <= 0:
        yield
        return
    timeout_cm = asyncio.timeout(total_timeout)
    try:
        async with timeout_cm:
            yield
    except TimeoutError:
        if timeout_cm.expired():
            raise RestorePreviewError(
                503,
                "preview_busy",
                "预演计算资源繁忙，请稍后重试。",
                retry_after=5,
            ) from None
        raise


def _serialize_preview_report(report: Mapping[str, Any]) -> bytes:
    return json.dumps(
        report, ensure_ascii=False, indent=2, sort_keys=True
    ).encode("utf-8")


def _validate_and_serialize_preview_report(report: Mapping[str, Any]) -> bytes:
    """Validate the public response schema and render JSON in one worker call.

    FastAPI normally runs response_model validation and JSONResponse rendering
    on the event loop. The POST endpoint instead calls this function inside
    the owned preview worker, then returns the resulting bytes through an
    explicit lease-owning response. The model is still declared on the route,
    so OpenAPI keeps the same schema and security contract.
    """
    from app.library.restore_schemas import RestorePreviewReport

    validated = RestorePreviewReport.model_validate(report)
    payload = validated.model_dump(mode="json", by_alias=True)
    return json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        indent=None,
        separators=(",", ":"),
    ).encode("utf-8")


async def preview_manifest(
    session: AsyncSession,
    library_id: int,
    identity: MaterialIdentity,
) -> PreviewReportHandle:
    async with _restore_deadline():
        async with _preview_admission() as lease:
            report = await _preview_manifest_admitted(
                session, library_id, identity, lease=lease
            )
            lease.add_hold()
            return PreviewReportHandle(report=report, lease=lease)


async def preview_manifest_response(
    session: AsyncSession,
    library_id: int,
    identity: MaterialIdentity,
) -> tuple[bytes, Any]:
    """Return validated JSON bytes plus the explicit lease for the response."""
    async with _restore_deadline():
        async with _preview_admission() as lease:
            report = await _preview_manifest_admitted(
                session, library_id, identity, lease=lease
            )
            raw = await _run_preview_cpu(
                _validate_and_serialize_preview_report, report, lease=lease
            )
            # The response object owns this hold until the ASGI send finishes.
            lease.add_hold()
            return raw, lease


async def _preview_manifest_admitted(
    session: AsyncSession,
    library_id: int,
    identity: MaterialIdentity,
    *,
    lease: Any = None,
) -> dict[str, Any]:
    if lease is None:
        lease = _CURRENT_PREVIEW_LEASE.get()
    material, library, job = await load_material(session, library_id, identity)
    library_snapshot = _PreviewLibrary(
        id=int(library.id),
        name=str(library.name or ""),
        account_id=int(library.account_id or 0),
        channel_id=int(library.channel_id or 0),
    )
    job_snapshot = _PreviewJob(id=int(job.id))
    # The material dataclass is immutable and contains no session/ORM state;
    # the snapshots below are the only library/job values the worker sees.
    _raw, verification, _parsed_meta, parsed = await _run_preview_cpu(
        _verify_manifest_bytes,
        material,
        library_snapshot,
        job_snapshot,
        lease=lease,
    )
    del _raw, _parsed_meta
    assert parsed is not None
    settings = get_settings()
    if isinstance(verification, dict):
        verification["cpu_worker"] = {
            "mode": "owned_thread_pool",
            "concurrency": int(settings.restore_preview_cpu_concurrency or 1),
            "admission_timeout_seconds": float(settings.restore_preview_cpu_timeout or 0),
            "python_audit": verification.get("engine") in {"rust", "shadow"},
        }
    all_paths = await _run_preview_cpu(_preview_paths, parsed, lease=lease)
    existing = await _load_existing(session, library_id, all_paths)
    file_ids_by_path: dict[str, int] = {}
    for row in existing:
        file_ids_by_path[row.rel_path] = 0
    if existing:
        for chunk in _chunks(all_paths, MAX_EXISTING_CHUNK):
            result = await session.execute(
                select(LibraryFile.id, LibraryFile.rel_path).where(
                    LibraryFile.library_id == library_id,
                    LibraryFile.rel_path.in_(chunk),
                )
            )
            for file_id, rel_path in result.all():
                file_ids_by_path[str(rel_path)] = int(file_id)
    return await _run_preview_cpu(
        _build_preview_report,
        material,
        library_snapshot,
        verification,
        parsed,
        existing,
        file_ids_by_path,
        lease=lease,
    )


async def list_manifests(
    session: AsyncSession,
    library_id: int,
    *,
    state: str = "",
    source: str = "",
    job_id: int | None = None,
    cursor: str = "",
    limit: int = 25,
) -> dict[str, Any]:
    if await session.get(Library, library_id) is None:
        raise RestorePreviewError(404, "library_not_found", "媒体库不存在。")
    materials = _materials_subquery(library_id)
    summary_rows = (
        await session.execute(
            select(
                materials.c.source,
                materials.c.state,
                func.count(),
                func.sum(materials.c.preview_ready),
                func.sum(case((materials.c.payload_len > 0, 1), else_=0)),
            ).group_by(materials.c.source, materials.c.state)
        )
    ).all()
    total = 0
    ledger_total = 0
    pointer_total = 0
    sent_total = 0
    preview_ready_total = 0
    with_payload_total = 0
    by_state: dict[str, int] = {}
    for row_source, row_state, count, ready, with_payload in summary_rows:
        count = int(count or 0)
        total += count
        if row_source == "ledger":
            ledger_total += count
        else:
            pointer_total += count
        if row_source == "ledger" and row_state == "sent":
            sent_total += count
        preview_ready_total += int(ready or 0)
        with_payload_total += int(with_payload or 0)
        key = str(row_state or "unknown")
        by_state[key] = by_state.get(key, 0) + count
    filters: list[Any] = []
    if source:
        if source not in {"ledger", "job_pointer"}:
            raise RestorePreviewError(422, "invalid_source", "source 只能是 ledger 或 job_pointer。")
        filters.append(materials.c.source == source)
    if state:
        if state == "pointer":
            filters.append(materials.c.source == "job_pointer")
        elif state in {"sent", "pending", "sending", "unknown", "failed"}:
            filters.append(and_(materials.c.source == "ledger", materials.c.state == state))
        else:
            raise RestorePreviewError(422, "invalid_state", "state 筛选值无效。")
    if job_id is not None:
        filters.append(materials.c.job_id == job_id)
    filtered_total = int(
        (await session.execute(select(func.count()).select_from(materials).where(*filters))).scalar_one() or 0
    )
    if cursor:
        cursor_dt, cursor_source, cursor_id = _decode_cursor(cursor)
        filters.append(
            or_(
                materials.c.sort_at < cursor_dt,
                and_(materials.c.sort_at == cursor_dt, materials.c.source < cursor_source),
                and_(
                    materials.c.sort_at == cursor_dt,
                    materials.c.source == cursor_source,
                    materials.c.id < cursor_id,
                ),
            )
        )
    rows = (
        await session.execute(
            select(materials)
            .where(*filters)
            .order_by(
                materials.c.sort_at.desc(),
                materials.c.source.desc(),
                materials.c.id.desc(),
            )
            .limit(limit + 1)
        )
    ).all()
    has_more = len(rows) > limit
    rows = rows[:limit]
    items = [_item_from_row(row, library_id) for row in rows]
    next_cursor = None
    if has_more and rows:
        last = rows[-1]
        next_cursor = _encode_cursor(last.sort_at, str(last.source), int(last.id))
    return {
        "generated_at": utc_iso(now()),
        "library_id": library_id,
        "summary": {
            "total": total,
            "ledger": ledger_total,
            "sent": sent_total,
            "pointer_only": pointer_total,
            "preview_ready": preview_ready_total,
            "with_payload": with_payload_total,
            "by_state": by_state,
        },
        "filters": {"state": state, "source": source, "job_id": job_id},
        "pagination": {
            "limit": limit,
            "total": filtered_total,
            "next_cursor": next_cursor,
            "has_more": has_more,
        },
        "items": items,
    }


async def download_manifest(
    session: AsyncSession,
    library_id: int,
    identity: MaterialIdentity,
) -> tuple[bytes, str, Any]:
    async with _restore_deadline():
        async with _preview_admission() as lease:
            material, library, job = await load_material(session, library_id, identity)
            library_snapshot = _PreviewLibrary(
                id=int(library.id),
                name=str(library.name or ""),
                account_id=int(library.account_id or 0),
                channel_id=int(library.channel_id or 0),
            )
            job_snapshot = _PreviewJob(id=int(job.id))
            raw, _verification, _parsed_meta, _parsed = await _run_preview_cpu(
                _verify_manifest_bytes,
                material,
                library_snapshot,
                job_snapshot,
                lease=lease,
            )
            del _verification, _parsed_meta, _parsed
            filename = _safe_filename(material)
            # Raw bytes are returned exactly as stored/encoded by the verifier.
            # The HTTP response takes this explicit hold and releases it in its
            # finally block after the send completes.
            lease.add_hold()
            return raw, filename, lease


async def preview_report(
    session: AsyncSession,
    library_id: int,
    identity: MaterialIdentity,
) -> tuple[bytes, str, Any]:
    async with _restore_deadline():
        async with _preview_admission() as lease:
            report = await _preview_manifest_admitted(
                session, library_id, identity, lease=lease
            )
            filename = _report_filename(report)
            raw = await _run_preview_cpu(
                _serialize_preview_report, report, lease=lease
            )
            lease.add_hold()
            return raw, filename, lease
