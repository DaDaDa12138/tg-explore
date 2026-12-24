"""Bounded, process-local read diagnostics for the library WebDAV path.

The collector intentionally keeps only aggregate counters, fixed histograms
and a small ring of recent requests.  It never stores media paths, document
ids, tokens or response bodies.  Metrics belong to one process and a rolling
24-hour window made of 5-minute buckets: old buckets are discarded even when
the scope itself stays active.  A restarted worker starts empty and multiple
workers do not share values.
"""
from __future__ import annotations

import math
import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Callable

from pydantic import BaseModel, ConfigDict

from app.utils import utc_iso

MAX_SCOPES = 64
MAX_RECENT = 20
MAX_AGE_SECONDS = 24 * 60 * 60
BUCKET_SECONDS = 5 * 60
BUCKET_COUNT = MAX_AGE_SECONDS // BUCKET_SECONDS
HIST_BUCKETS_MS = (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 30000, 60000)
HIST_OVERFLOW_VALUE_MS = 60001.0
HISTOGRAM_BUCKETS = len(HIST_BUCKETS_MS) + 1
MIN_P50_SAMPLES = 5
MIN_P95_SAMPLES = 20
TECHNICAL_INFO = {
    "planner_engine": "python",
    "range_planning": "local-first",
    "cache_namespace": "library/account/version/part/chunk/document",
    "metadata_cache": "MessageCache",
    "coalescing": "ChunkCache singleflight",
    "diagnostics_window": "rolling-24h",
    "diagnostics_bucket_seconds": str(BUCKET_SECONDS),
}


class ReadDiagnosticScope(BaseModel):
    model_config = ConfigDict(extra="forbid")
    library_id: int
    account_id: int


class ReadDiagnosticCache(BaseModel):
    model_config = ConfigDict(extra="forbid")
    hits: int
    misses: int
    coalesced: int
    bypasses: int


class ReadDiagnosticPercentile(BaseModel):
    model_config = ConfigDict(extra="forbid")
    samples: int
    p50: float | None
    p95: float | None
    method: str = "fixed-histogram-upper-bound"
    p50_overflow: bool = False
    p95_overflow: bool = False
    overflow_samples: int = 0


class ReadDiagnosticSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    media_requests: int
    started_in_window: int = 0
    settled_in_window: int = 0
    settled_from_outside_window: int = 0
    active: int
    completed: int
    cancelled: int
    failed: int
    rejected_requests: int
    metadata_only_requests: int
    webdav_metadata_requests: int
    bytes_sent: int
    bytes_expected: int
    reader_bytes: int
    upstream_media_bytes: int
    metadata_calls: int
    telegram_metadata_calls: int
    touched_parts: int
    legacy_touched_parts: int
    identity_lock_calls: int
    cache: ReadDiagnosticCache
    cache_hits_with_identity_rpc: int
    cache_hits_without_identity_rpc: int
    first_byte_ms: ReadDiagnosticPercentile
    server_first_body_ms: ReadDiagnosticPercentile
    reader_first_chunk_ms: ReadDiagnosticPercentile
    last_media_at: str | None
    last_metadata_at: str | None
    last_error: str | None


class ReadDiagnosticRecent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: int
    started_at: str
    finished_at: str | None
    kind: str
    source: str
    range_start: int
    range_end: int
    status: str
    sent_bytes: int
    expected_bytes: int
    reader_bytes: int
    upstream_bytes: int
    metadata_calls: int
    touched_parts: int
    legacy_touched_parts: int
    identity_lock_calls: int
    cache_hits: int
    cache_misses: int
    cache_coalesced: int
    cache_bypasses: int
    cache_hits_with_identity_rpc: int
    cache_hits_without_identity_rpc: int
    first_byte_ms: float | None
    server_first_body_ms: float | None
    reader_first_chunk_ms: float | None
    preflight_ms: float | None
    identity_lock_ms: float | None
    error_code: str | None


class ReadDiagnosticsLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_scopes: int
    max_recent: int
    max_age_seconds: int
    bucket_seconds: int
    buckets: int
    max_loss_scopes: int = 0


class ReadDiagnosticsProcessHistory(BaseModel):
    model_config = ConfigDict(extra="forbid")
    evicted_scopes: int = 0
    untracked_requests: int = 0
    loss_records_dropped: int = 0
    since: str


class ReadDiagnosticsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: ReadDiagnosticScope
    process_local: bool
    shared_across_workers: bool
    coverage: str = "full"
    coverage_reason: str | None = None
    tracked: bool = True
    active_untracked_requests: int = 0
    evicted_scopes: int = 0
    untracked_requests: int = 0
    scope_evicted_in_window: int = 0
    scope_untracked_in_window: int = 0
    process_history: ReadDiagnosticsProcessHistory
    observed_since: str
    updated_at: str | None
    window_seconds: int
    summary: ReadDiagnosticSummary
    recent: list[ReadDiagnosticRecent]
    technical: dict[str, str]
    limits: ReadDiagnosticsLimits


def classify_read_error(exc: BaseException) -> str:
    """Map an exception to a small, stable, non-sensitive category."""
    name = type(exc).__name__
    text = str(exc).lower()
    if "floodwait" in name or "flood wait" in text:
        return "rate_limited"
    if "cancelled" in name or "generator" in name:
        return "cancelled"
    if "another account" in text or "another channel" in text or "another library" in text:
        return "scope_mismatch"
    # Structural planning failures are invalid ranges, even when the message
    # mentions a document size. Keep this before the identity checks below,
    # which use the bare word "document" for a changed remote document.
    if (
        "range" in text
        or "gap" in text
        or "overlap" in text
        or "before the first" in text
        or "not covered" in text
        or "ends at" in text
        or "invalid part" in text
        or "duplicate" in text
        or "not contiguous" in text
        or "document size does not match" in text
        or "is not a channel peer" in text
        or "invalid channel identity" in text
        or "parts_json" in text
        or "must be an integer" in text
        or "outside signed 64-bit" in text
        or "is below" in text
        or "negative document" in text
        or "missing message_id" in text
        or "entry is not an object" in text
        or "has no uploaded parts" in text
    ):
        return "invalid_range"
    if "short" in text or "no data" in text or "ended at" in text:
        return "short_read"
    if (
        "document" in text
        or "belongs to another" in text
        or "expected document" in text
        or "file snapshot" in text
        or "has no message_id" in text
    ):
        return "identity_changed"
    if "not connected" in text or "no sender" in text:
        return "account_unavailable"
    if "cache" in text or "disk" in text:
        return "cache_unavailable"
    if isinstance(exc, TimeoutError) or "timeout" in text or "timed out" in text:
        return "upstream_timeout"
    return "read_failed"


def _hist_bucket(value_ms: float) -> int:
    if value_ms > HIST_BUCKETS_MS[-1]:
        return HISTOGRAM_BUCKETS - 1
    for index, upper in enumerate(HIST_BUCKETS_MS):
        if value_ms <= upper:
            return index
    return HISTOGRAM_BUCKETS - 1


@dataclass
class _Bucket:
    started: int = 0
    # Distribution of (finish bucket index - start bucket index), clamped to
    # [-bucket_count, bucket_count].  At snapshot time this lets us derive how
    # many in-window settlements had a start bucket outside the *snapshot*
    # window (either expired earlier or, after a wall-clock rollback, in the
    # future relative to the current window).  Bounded: 2*bucket_count+1 ints.
    settled_start_ages: list[int] = field(default_factory=list)
    completed: int = 0
    cancelled: int = 0
    failed: int = 0
    rejected_requests: int = 0
    metadata_only_requests: int = 0
    bytes_sent: int = 0
    bytes_expected: int = 0
    reader_bytes: int = 0
    upstream_media_bytes: int = 0
    metadata_calls: int = 0
    touched_parts: int = 0
    legacy_touched_parts: int = 0
    identity_lock_calls: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    cache_coalesced: int = 0
    cache_bypasses: int = 0
    cache_hits_with_identity_rpc: int = 0
    cache_hits_without_identity_rpc: int = 0
    server_histogram: list[int] = field(default_factory=lambda: [0] * HISTOGRAM_BUCKETS)
    server_samples: int = 0
    reader_histogram: list[int] = field(default_factory=lambda: [0] * HISTOGRAM_BUCKETS)
    reader_samples: int = 0


@dataclass
class _LossRecord:
    last_at: float
    evicted: int = 0
    untracked: int = 0


@dataclass
class _Scope:
    library_id: int
    account_id: int
    created_at: datetime
    updated_at: datetime
    last_seen_monotonic: float
    buckets: OrderedDict[int, _Bucket] = field(default_factory=OrderedDict)
    recent: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=MAX_RECENT))
    active: int = 0
    last_media_at: datetime | None = None
    last_metadata_at: datetime | None = None
    last_error: str | None = None
    last_error_at: datetime | None = None
    tracked: bool = True
    loss: _LossRecord | None = None


class ReadObservation:
    """Per-request accumulator; call :meth:`finish` exactly once."""

    __slots__ = (
        "diagnostics",
        "scope",
        "record",
        "started_monotonic",
        "reader_first_chunk_seconds",
        "server_first_body_seconds",
        "headers_sent_seconds",
        "preflight_seconds",
        "identity_lock_seconds",
        "identity_lock_started",
        "upstream_bytes",
        "reader_bytes",
        "asgi_accepted_bytes",
        "metadata_calls",
        "touched_parts",
        "legacy_touched_parts",
        "identity_lock_calls",
        "cache_hits",
        "cache_misses",
        "cache_coalesced_count",
        "cache_bypasses_count",
        "error_code",
        "untracked",
        "_finished",
    )

    def __init__(self, diagnostics: "ReadDiagnostics", scope: _Scope, record: dict[str, Any]) -> None:
        self.diagnostics = diagnostics
        self.scope = scope
        self.record = record
        self.started_monotonic = self.diagnostics._monotonic()
        self.reader_first_chunk_seconds: float | None = None
        self.server_first_body_seconds: float | None = None
        self.headers_sent_seconds: float | None = None
        self.preflight_seconds: float | None = None
        self.identity_lock_seconds: float | None = None
        self.identity_lock_started: float | None = None
        self.upstream_bytes = 0
        self.reader_bytes = 0
        self.asgi_accepted_bytes = 0
        self.metadata_calls = 0
        self.touched_parts = 0
        self.legacy_touched_parts = 0
        self.identity_lock_calls = 0
        self.cache_hits = 0
        self.cache_misses = 0
        self.cache_coalesced_count = 0
        self.cache_bypasses_count = 0
        self.error_code: str | None = None
        self.untracked = not scope.tracked
        self._finished = False

    def mark_reader_first_chunk(self) -> None:
        if self.reader_first_chunk_seconds is None:
            self.reader_first_chunk_seconds = max(
                0.0, self.diagnostics._monotonic() - self.started_monotonic
            )

    def mark_server_first_body(self) -> None:
        if self.server_first_body_seconds is None:
            self.server_first_body_seconds = max(
                0.0, self.diagnostics._monotonic() - self.started_monotonic
            )

    def mark_headers_sent(self) -> None:
        if self.headers_sent_seconds is None:
            self.headers_sent_seconds = max(
                0.0, self.diagnostics._monotonic() - self.started_monotonic
            )

    def mark_preflight_complete(self) -> None:
        if self.preflight_seconds is None:
            self.preflight_seconds = max(
                0.0, self.diagnostics._monotonic() - self.started_monotonic
            )

    def mark_identity_lock_start(self) -> None:
        if self.identity_lock_started is None:
            self.identity_lock_started = self.diagnostics._monotonic()

    def mark_identity_lock_complete(self) -> None:
        if self.identity_lock_seconds is None:
            started = (
                self.identity_lock_started
                if self.identity_lock_started is not None
                else self.started_monotonic
            )
            self.identity_lock_seconds = max(0.0, self.diagnostics._monotonic() - started)

    def note_reader_bytes(self, size: int) -> None:
        if size > 0:
            self.reader_bytes += int(size)

    def note_asgi_accepted(self, size: int) -> None:
        if size > 0:
            self.asgi_accepted_bytes += int(size)

    def note_upstream(self, size: int) -> None:
        if size > 0:
            self.upstream_bytes += int(size)

    def note_metadata_call(self) -> None:
        self.metadata_calls += 1

    def note_touched(self, *, total: int, legacy: int) -> None:
        self.touched_parts = max(self.touched_parts, int(total))
        self.legacy_touched_parts = max(self.legacy_touched_parts, int(legacy))

    def note_identity_lock_call(self, count: int = 1) -> None:
        if count > 0:
            self.identity_lock_calls += int(count)

    def cache_hit(self) -> None:
        self.cache_hits += 1

    def cache_miss(self) -> None:
        self.cache_misses += 1

    def cache_coalesced(self) -> None:
        self.cache_coalesced_count += 1

    def cache_bypass(self) -> None:
        self.cache_bypasses_count += 1

    def fail(self, error_code: str) -> None:
        if not self.error_code:
            self.error_code = error_code

    def finish(self, status: str, *, sent_bytes: int | None = None, expected_bytes: int = 0) -> None:
        if self._finished:
            return
        self._finished = True
        if (
            status == "complete"
            and sent_bytes is not None
            and self.asgi_accepted_bytes == 0
        ):
            # Backwards-compatible path for legacy unit tests that never
            # observed ASGI sends. Failed/cancelled responses never invent
            # accepted bytes; real WebDAV paths do not pass sent_bytes.
            self.asgi_accepted_bytes = max(0, int(sent_bytes))
        self.diagnostics._finish(self, status, expected_bytes=expected_bytes)


class ReadDiagnostics:
    """Process-local, bounded diagnostics keyed by (library_id, account_id)."""

    def __init__(
        self,
        *,
        max_scopes: int = MAX_SCOPES,
        max_recent: int = MAX_RECENT,
        max_age_seconds: int = MAX_AGE_SECONDS,
        max_loss_scopes: int | None = None,
        clock: Callable[[], float] | None = None,
        monotonic: Callable[[], float] | None = None,
    ) -> None:
        self.max_scopes = max(1, int(max_scopes))
        self.max_recent = max(1, int(max_recent))
        self.max_age_seconds = max(BUCKET_SECONDS, int(max_age_seconds))
        self.bucket_seconds = BUCKET_SECONDS
        self.bucket_count = max(1, self.max_age_seconds // self.bucket_seconds)
        self._clock = clock or time.time
        self._monotonic = monotonic or time.monotonic
        self._scopes: OrderedDict[tuple[int, int], _Scope] = OrderedDict()
        self.max_loss_scopes = max(
            1,
            int(max_loss_scopes)
            if max_loss_scopes is not None
            else max(64, self.max_scopes * 2),
        )
        self._losses: OrderedDict[tuple[int, int], _LossRecord] = OrderedDict()
        # Exact count of live untracked media requests per scope.  This is
        # separate from the windowed loss record so that evicting a loss
        # record can never make a still-running untracked request disappear.
        # Its size is bounded by actual concurrent untracked requests.
        self._active_untracked: dict[tuple[int, int], int] = {}
        self._loss_dropped_at: float | None = None
        self.evicted_scopes = 0
        self.untracked_requests = 0
        self.loss_records_dropped = 0
        self._sequence = 0
        self.started_at = self._now()

    def _now(self) -> datetime:
        return datetime.fromtimestamp(self._clock(), tz=timezone.utc).replace(tzinfo=None)

    def _new_scope(self, library_id: int, account_id: int, *, tracked: bool = True) -> _Scope:
        current = self._now()
        return _Scope(
            library_id=int(library_id),
            account_id=int(account_id),
            created_at=current,
            updated_at=current,
            last_seen_monotonic=self._monotonic(),
            recent=deque(maxlen=self.max_recent),
            tracked=tracked,
        )

    def _prune_scope(self, scope: _Scope, now_ts: float) -> None:
        current_index = int(now_ts // self.bucket_seconds)
        if scope.buckets and current_index < max(scope.buckets):
            # A wall-clock rollback must not create negative buckets or keep
            # values that would look like the future. Start a fresh window.
            scope.buckets.clear()
            scope.recent.clear()
            scope.last_media_at = None
            scope.last_metadata_at = None
            scope.last_error = None
            scope.last_error_at = None
            scope.created_at = datetime.fromtimestamp(
                now_ts, tz=timezone.utc
            ).replace(tzinfo=None)
        cutoff_index = current_index - self.bucket_count + 1
        for index in list(scope.buckets):
            if index < cutoff_index:
                scope.buckets.pop(index, None)
        cutoff_ts = now_ts - self.max_age_seconds
        while scope.recent and float(scope.recent[0].get("_started_epoch", now_ts)) < cutoff_ts:
            scope.recent.popleft()
        cutoff_dt = datetime.fromtimestamp(cutoff_ts, tz=timezone.utc).replace(tzinfo=None)
        if scope.last_media_at is not None and scope.last_media_at < cutoff_dt:
            scope.last_media_at = None
        if scope.last_metadata_at is not None and scope.last_metadata_at < cutoff_dt:
            scope.last_metadata_at = None
        if scope.last_error_at is not None and scope.last_error_at < cutoff_dt:
            scope.last_error = None
            scope.last_error_at = None

    def _prune_losses(self, now_ts: float) -> None:
        cutoff = now_ts - self.max_age_seconds
        for key in list(self._losses):
            record = self._losses[key]
            if record.last_at < cutoff:
                self._losses.pop(key, None)

    def _loss_record(self, key: tuple[int, int], now_ts: float) -> _LossRecord | None:
        record = self._losses.get(key)
        if record is None:
            return None
        if record.last_at >= now_ts - self.max_age_seconds:
            return record
        return None

    def _note_loss(
        self,
        key: tuple[int, int],
        now_ts: float,
        *,
        evicted: int = 0,
        untracked: int = 0,
    ) -> _LossRecord:
        self._prune_losses(now_ts)
        record = self._losses.get(key)
        if record is None:
            if len(self._losses) >= self.max_loss_scopes:
                victim = next(iter(self._losses))
                self._losses.pop(victim, None)
                self.loss_records_dropped += 1
                self._loss_dropped_at = now_ts
            record = _LossRecord(last_at=now_ts)
            self._losses[key] = record
        else:
            self._losses.move_to_end(key)
        record.last_at = max(record.last_at, now_ts)
        record.evicted += evicted
        record.untracked += untracked
        return record

    def _prune(self) -> None:
        now_ts = self._clock()
        self._prune_losses(now_ts)
        for key, scope in list(self._scopes.items()):
            self._prune_scope(scope, now_ts)
            if scope.active == 0 and not scope.buckets and not scope.recent:
                self._scopes.pop(key, None)
        while len(self._scopes) > self.max_scopes:
            victim = next(
                (candidate for candidate, item in self._scopes.items() if item.active == 0),
                None,
            )
            if victim is None:
                break
            self._scopes.pop(victim, None)
            self.evicted_scopes += 1
            self._note_loss(victim, now_ts, evicted=1)

    def _scope(self, library_id: int, account_id: int) -> _Scope:
        now_ts = self._clock()
        self._prune()
        key = (int(library_id), int(account_id))
        scope = self._scopes.get(key)
        if scope is not None:
            self._scopes.move_to_end(key)
            scope.updated_at = self._now()
            scope.last_seen_monotonic = self._monotonic()
            return scope
        if len(self._scopes) >= self.max_scopes:
            # Active scopes are pinned. Prefer the least-recently-used idle
            # scope; only when every slot is active does the new request run
            # untracked, recorded as a bounded, windowed loss for this scope.
            victim = next(
                (candidate for candidate, item in self._scopes.items() if item.active == 0),
                None,
            )
            if victim is not None:
                self._scopes.pop(victim, None)
                self.evicted_scopes += 1
                self._note_loss(victim, now_ts, evicted=1)
            else:
                self.untracked_requests += 1
                record = self._note_loss(key, now_ts, untracked=1)
                scope = self._new_scope(key[0], key[1], tracked=False)
                scope.loss = record
                return scope
        scope = self._new_scope(key[0], key[1])
        self._scopes[key] = scope
        return scope

    def _bucket(self, scope: _Scope, now_ts: float) -> _Bucket:
        index = int(now_ts // self.bucket_seconds)
        bucket = scope.buckets.get(index)
        if bucket is None:
            bucket = _Bucket(settled_start_ages=[0] * (2 * self.bucket_count + 1))
            scope.buckets[index] = bucket
        return bucket

    def begin_media(
        self,
        library_id: int,
        account_id: int,
        *,
        range_start: int,
        range_end: int,
        source: str = "webdav",
    ) -> ReadObservation:
        now_ts = self._clock()
        now_dt = self._now()
        scope = self._scope(library_id, account_id)
        self._prune_scope(scope, now_ts)
        bucket = self._bucket(scope, now_ts)
        self._sequence += 1
        record: dict[str, Any] = {
            "id": self._sequence,
            "started_at": utc_iso(now_dt),
            "_started_epoch": now_ts,
            "finished_at": None,
            "kind": "media",
            "source": source,
            "range_start": int(range_start),
            "range_end": int(range_end),
            "status": "active",
            "sent_bytes": 0,
            "expected_bytes": int(max(0, range_end - range_start)),
            "reader_bytes": 0,
            "upstream_bytes": 0,
            "metadata_calls": 0,
            "touched_parts": 0,
            "legacy_touched_parts": 0,
            "identity_lock_calls": 0,
            "cache_hits": 0,
            "cache_misses": 0,
            "cache_coalesced": 0,
            "cache_bypasses": 0,
            "cache_hits_with_identity_rpc": 0,
            "cache_hits_without_identity_rpc": 0,
            "first_byte_ms": None,
            "server_first_body_ms": None,
            "reader_first_chunk_ms": None,
            "preflight_ms": None,
            "identity_lock_ms": None,
            "error_code": None,
        }
        scope.recent.append(record)
        bucket.started += 1
        scope.active += 1
        if not scope.tracked:
            key = (scope.library_id, scope.account_id)
            self._active_untracked[key] = self._active_untracked.get(key, 0) + 1
        scope.last_media_at = now_dt
        scope.updated_at = now_dt
        scope.last_seen_monotonic = self._monotonic()
        return ReadObservation(self, scope, record)

    def _finish(self, observation: ReadObservation, status: str, *, expected_bytes: int) -> None:
        scope = observation.scope
        now_ts = self._clock()
        now_dt = self._now()
        self._prune_scope(scope, now_ts)
        bucket = self._bucket(scope, now_ts)
        finish_index = int(now_ts // self.bucket_seconds)
        start_index = int(
            float(observation.record.get("_started_epoch", now_ts)) // self.bucket_seconds
        )
        age = max(-self.bucket_count, min(self.bucket_count, finish_index - start_index))
        bucket.settled_start_ages[age + self.bucket_count] += 1
        scope.active = max(0, scope.active - 1)
        if status == "complete":
            bucket.completed += 1
        elif status == "cancelled":
            bucket.cancelled += 1
        else:
            status = "failed"
            bucket.failed += 1
        sent = max(0, int(observation.asgi_accepted_bytes))
        expected = max(0, int(expected_bytes))
        bucket.bytes_sent += sent
        bucket.bytes_expected += expected
        bucket.reader_bytes += observation.reader_bytes
        bucket.upstream_media_bytes += observation.upstream_bytes
        bucket.metadata_calls += observation.metadata_calls
        bucket.touched_parts += observation.touched_parts
        bucket.legacy_touched_parts += observation.legacy_touched_parts
        bucket.identity_lock_calls += observation.identity_lock_calls
        bucket.cache_hits += observation.cache_hits
        bucket.cache_misses += observation.cache_misses
        bucket.cache_coalesced += observation.cache_coalesced_count
        bucket.cache_bypasses += observation.cache_bypasses_count
        if observation.identity_lock_calls > 0:
            bucket.cache_hits_with_identity_rpc += observation.cache_hits
        else:
            bucket.cache_hits_without_identity_rpc += observation.cache_hits
        if observation.server_first_body_seconds is not None:
            bucket.server_histogram[_hist_bucket(observation.server_first_body_seconds * 1000.0)] += 1
            bucket.server_samples += 1
        if observation.reader_first_chunk_seconds is not None:
            bucket.reader_histogram[_hist_bucket(observation.reader_first_chunk_seconds * 1000.0)] += 1
            bucket.reader_samples += 1
        scope.last_media_at = now_dt
        if observation.error_code:
            scope.last_error = observation.error_code
            scope.last_error_at = now_dt
        scope.updated_at = now_dt
        scope.last_seen_monotonic = self._monotonic()
        if observation.untracked:
            key = (scope.library_id, scope.account_id)
            remaining = max(0, self._active_untracked.get(key, 0) - 1)
            if remaining:
                self._active_untracked[key] = remaining
            else:
                self._active_untracked.pop(key, None)
        if not scope.tracked and scope.loss is not None:
            scope.loss.last_at = max(scope.loss.last_at, now_ts)
        observation.record.update(
            {
                "finished_at": utc_iso(now_dt),
                "status": status,
                "sent_bytes": sent,
                "expected_bytes": expected,
                "reader_bytes": observation.reader_bytes,
                "upstream_bytes": observation.upstream_bytes,
                "metadata_calls": observation.metadata_calls,
                "touched_parts": observation.touched_parts,
                "legacy_touched_parts": observation.legacy_touched_parts,
                "identity_lock_calls": observation.identity_lock_calls,
                "cache_hits": observation.cache_hits,
                "cache_misses": observation.cache_misses,
                "cache_coalesced": observation.cache_coalesced_count,
                "cache_bypasses": observation.cache_bypasses_count,
                "cache_hits_with_identity_rpc": (
                    observation.cache_hits if observation.identity_lock_calls > 0 else 0
                ),
                "cache_hits_without_identity_rpc": (
                    0 if observation.identity_lock_calls > 0 else observation.cache_hits
                ),
                "first_byte_ms": (
                    round(observation.server_first_body_seconds * 1000.0, 3)
                    if observation.server_first_body_seconds is not None
                    else None
                ),
                "server_first_body_ms": (
                    round(observation.server_first_body_seconds * 1000.0, 3)
                    if observation.server_first_body_seconds is not None
                    else None
                ),
                "reader_first_chunk_ms": (
                    round(observation.reader_first_chunk_seconds * 1000.0, 3)
                    if observation.reader_first_chunk_seconds is not None
                    else None
                ),
                "preflight_ms": (
                    round(observation.preflight_seconds * 1000.0, 3)
                    if observation.preflight_seconds is not None
                    else None
                ),
                "identity_lock_ms": (
                    round(observation.identity_lock_seconds * 1000.0, 3)
                    if observation.identity_lock_seconds is not None
                    else None
                ),
                "error_code": observation.error_code,
            }
        )

    def record_metadata(self, library_id: int, account_id: int, method: str) -> None:
        now_ts = self._clock()
        scope = self._scope(library_id, account_id)
        self._prune_scope(scope, now_ts)
        bucket = self._bucket(scope, now_ts)
        bucket.metadata_only_requests += 1
        scope.last_metadata_at = self._now()
        scope.updated_at = scope.last_metadata_at
        scope.last_seen_monotonic = self._monotonic()

    def record_rejected(
        self,
        library_id: int,
        account_id: int,
        *,
        error_code: str,
        range_start: int = 0,
        range_end: int = 0,
        source: str = "webdav",
    ) -> None:
        now_ts = self._clock()
        now_dt = self._now()
        scope = self._scope(library_id, account_id)
        self._prune_scope(scope, now_ts)
        bucket = self._bucket(scope, now_ts)
        self._sequence += 1
        bucket.rejected_requests += 1
        scope.last_error = error_code
        scope.last_error_at = now_dt
        scope.updated_at = now_dt
        scope.last_seen_monotonic = self._monotonic()
        scope.recent.append(
            {
                "id": self._sequence,
                "started_at": utc_iso(now_dt),
                "_started_epoch": now_ts,
                "finished_at": utc_iso(now_dt),
                "kind": "media",
                "source": source,
                "range_start": int(range_start),
                "range_end": int(range_end),
                "status": "failed",
                "sent_bytes": 0,
                "expected_bytes": int(max(0, range_end - range_start)),
                "reader_bytes": 0,
                "upstream_bytes": 0,
                "metadata_calls": 0,
                "touched_parts": 0,
                "legacy_touched_parts": 0,
                "identity_lock_calls": 0,
                "cache_hits": 0,
                "cache_misses": 0,
                "cache_coalesced": 0,
                "cache_bypasses": 0,
                "cache_hits_with_identity_rpc": 0,
                "cache_hits_without_identity_rpc": 0,
                "first_byte_ms": None,
                "server_first_body_ms": None,
                "reader_first_chunk_ms": None,
                "preflight_ms": None,
                "identity_lock_ms": None,
                "error_code": error_code,
            }
        )

    @staticmethod
    def _percentile(histogram: list[int], samples: int, fraction: float) -> tuple[float | None, bool]:
        minimum = MIN_P50_SAMPLES if fraction <= 0.50 else MIN_P95_SAMPLES
        if samples < minimum:
            return None, False
        target = min(samples, max(1, int(math.ceil(fraction * samples))))
        cumulative = 0
        for index, count in enumerate(histogram):
            cumulative += count
            if cumulative >= target:
                if index >= len(HIST_BUCKETS_MS):
                    return HIST_OVERFLOW_VALUE_MS, True
                return float(HIST_BUCKETS_MS[index]), False
        return HIST_OVERFLOW_VALUE_MS, True

    def _process_history(self) -> dict[str, Any]:
        return {
            "evicted_scopes": self.evicted_scopes,
            "untracked_requests": self.untracked_requests,
            "loss_records_dropped": self.loss_records_dropped,
            "since": utc_iso(self.started_at),
        }

    def _empty_snapshot(
        self,
        key: tuple[int, int],
        *,
        coverage: str = "full",
        tracked: bool = True,
        active: int = 0,
        active_untracked_requests: int = 0,
        coverage_reason: str | None = None,
        loss: _LossRecord | None = None,
    ) -> dict[str, Any]:
        now_dt = self._now()
        if tracked:
            observed = max(
                self.started_at, now_dt - timedelta(seconds=self.max_age_seconds)
            )
            observed = min(observed, now_dt)
        else:
            observed = now_dt
        return {
            "scope": {"library_id": key[0], "account_id": key[1]},
            "process_local": True,
            "shared_across_workers": False,
            "coverage": coverage,
            "coverage_reason": coverage_reason,
            "tracked": tracked,
            "active_untracked_requests": active_untracked_requests,
            "evicted_scopes": self.evicted_scopes,
            "untracked_requests": self.untracked_requests,
            "scope_evicted_in_window": loss.evicted if loss is not None else 0,
            "scope_untracked_in_window": loss.untracked if loss is not None else 0,
            "process_history": self._process_history(),
            "observed_since": utc_iso(observed),
            "updated_at": None,
            "window_seconds": self.max_age_seconds,
            "summary": self._summary(
                started_in_window=0,
                settled_from_outside_window=0,
                active=active,
                completed=0,
                cancelled=0,
                failed=0,
                rejected_requests=0,
                metadata_only_requests=0,
                bytes_sent=0,
                bytes_expected=0,
                reader_bytes=0,
                upstream_media_bytes=0,
                metadata_calls=0,
                touched_parts=0,
                legacy_touched_parts=0,
                identity_lock_calls=0,
                cache_hits=0,
                cache_misses=0,
                cache_coalesced=0,
                cache_bypasses=0,
                cache_hits_with_identity_rpc=0,
                cache_hits_without_identity_rpc=0,
                server_histogram=[0] * HISTOGRAM_BUCKETS,
                server_samples=0,
                reader_histogram=[0] * HISTOGRAM_BUCKETS,
                reader_samples=0,
                last_media_at=None,
                last_metadata_at=None,
                last_error=None,
            ),
            "recent": [],
            "technical": dict(TECHNICAL_INFO),
            "limits": self._limits(),
        }

    def _limits(self) -> dict[str, int]:
        return {
            "max_scopes": self.max_scopes,
            "max_recent": self.max_recent,
            "max_age_seconds": self.max_age_seconds,
            "bucket_seconds": self.bucket_seconds,
            "buckets": self.bucket_count,
            "max_loss_scopes": self.max_loss_scopes,
        }

    def _summary(
        self,
        *,
        started_in_window: int,
        settled_from_outside_window: int,
        active: int,
        completed: int,
        cancelled: int,
        failed: int,
        rejected_requests: int,
        metadata_only_requests: int,
        bytes_sent: int,
        bytes_expected: int,
        reader_bytes: int,
        upstream_media_bytes: int,
        metadata_calls: int,
        touched_parts: int,
        legacy_touched_parts: int,
        identity_lock_calls: int,
        cache_hits: int,
        cache_misses: int,
        cache_coalesced: int,
        cache_bypasses: int,
        cache_hits_with_identity_rpc: int,
        cache_hits_without_identity_rpc: int,
        server_histogram: list[int],
        server_samples: int,
        reader_histogram: list[int],
        reader_samples: int,
        last_media_at: datetime | None,
        last_metadata_at: datetime | None,
        last_error: str | None,
    ) -> dict[str, Any]:
        server_p50, server_p50_over = self._percentile(server_histogram, server_samples, 0.50)
        server_p95, server_p95_over = self._percentile(server_histogram, server_samples, 0.95)
        if server_p50 is not None and server_p95 is not None and server_p95 < server_p50:
            server_p95 = server_p50
            server_p95_over = server_p50_over
        reader_p50, reader_p50_over = self._percentile(reader_histogram, reader_samples, 0.50)
        reader_p95, reader_p95_over = self._percentile(reader_histogram, reader_samples, 0.95)
        if reader_p50 is not None and reader_p95 is not None and reader_p95 < reader_p50:
            reader_p95 = reader_p50
            reader_p95_over = reader_p50_over
        server_overflow = server_histogram[-1] if len(server_histogram) >= HISTOGRAM_BUCKETS else 0
        reader_overflow = reader_histogram[-1] if len(reader_histogram) >= HISTOGRAM_BUCKETS else 0
        settled_in_window = completed + cancelled + failed
        return {
            "media_requests": started_in_window,
            "started_in_window": started_in_window,
            "settled_in_window": settled_in_window,
            "settled_from_outside_window": settled_from_outside_window,
            "active": active,
            "completed": completed,
            "cancelled": cancelled,
            "failed": failed,
            "rejected_requests": rejected_requests,
            "metadata_only_requests": metadata_only_requests,
            "webdav_metadata_requests": metadata_only_requests,
            "bytes_sent": bytes_sent,
            "bytes_expected": bytes_expected,
            "reader_bytes": reader_bytes,
            "upstream_media_bytes": upstream_media_bytes,
            "metadata_calls": metadata_calls,
            "telegram_metadata_calls": metadata_calls,
            "touched_parts": touched_parts,
            "legacy_touched_parts": legacy_touched_parts,
            "identity_lock_calls": identity_lock_calls,
            "cache": {
                "hits": cache_hits,
                "misses": cache_misses,
                "coalesced": cache_coalesced,
                "bypasses": cache_bypasses,
            },
            "cache_hits_with_identity_rpc": cache_hits_with_identity_rpc,
            "cache_hits_without_identity_rpc": cache_hits_without_identity_rpc,
            "first_byte_ms": {
                "samples": server_samples,
                "p50": server_p50,
                "p95": server_p95,
                "method": "fixed-histogram-overflow" if server_overflow else "fixed-histogram-upper-bound",
                "p50_overflow": server_p50_over,
                "p95_overflow": server_p95_over,
                "overflow_samples": server_overflow,
            },
            "server_first_body_ms": {
                "samples": server_samples,
                "p50": server_p50,
                "p95": server_p95,
                "method": "fixed-histogram-overflow" if server_overflow else "fixed-histogram-upper-bound",
                "p50_overflow": server_p50_over,
                "p95_overflow": server_p95_over,
                "overflow_samples": server_overflow,
            },
            "reader_first_chunk_ms": {
                "samples": reader_samples,
                "p50": reader_p50,
                "p95": reader_p95,
                "method": "fixed-histogram-overflow" if reader_overflow else "fixed-histogram-upper-bound",
                "p50_overflow": reader_p50_over,
                "p95_overflow": reader_p95_over,
                "overflow_samples": reader_overflow,
            },
            "last_media_at": utc_iso(last_media_at),
            "last_metadata_at": utc_iso(last_metadata_at),
            "last_error": last_error,
        }

    def snapshot(self, library_id: int, account_id: int) -> dict[str, Any]:
        # Read-only: never evict data-bearing scopes here. Only expired loss
        # metadata and the requested scope's own rolling window are pruned.
        now_ts = self._clock()
        self._prune_losses(now_ts)
        key = (int(library_id), int(account_id))
        scope = self._scopes.get(key)
        record = self._loss_record(key, now_ts)
        active_untracked = self._active_untracked.get(key, 0)
        loss_dropped_recent = (
            self._loss_dropped_at is not None
            and now_ts - self._loss_dropped_at <= self.max_age_seconds
        )
        if scope is None:
            if active_untracked > 0:
                return self._empty_snapshot(
                    key,
                    coverage="untracked",
                    tracked=False,
                    active=active_untracked,
                    active_untracked_requests=active_untracked,
                    coverage_reason="active_untracked_requests",
                    loss=record,
                )
            if record is not None and (record.evicted or record.untracked):
                return self._empty_snapshot(
                    key,
                    coverage="partial",
                    active_untracked_requests=active_untracked,
                    coverage_reason=(
                        "scope_evicted_in_window"
                        if record.evicted
                        else "scope_untracked_in_window"
                    ),
                    loss=record,
                )
            if loss_dropped_recent:
                return self._empty_snapshot(
                    key,
                    coverage="unknown",
                    tracked=False,
                    active_untracked_requests=active_untracked,
                    coverage_reason="loss_records_dropped_in_window",
                )
            return self._empty_snapshot(key)
        self._prune_scope(scope, now_ts)
        totals = _Bucket(settled_start_ages=[0] * (2 * self.bucket_count + 1))
        for bucket in scope.buckets.values():
            for name in (
                "started",
                "completed",
                "cancelled",
                "failed",
                "rejected_requests",
                "metadata_only_requests",
                "bytes_sent",
                "bytes_expected",
                "reader_bytes",
                "upstream_media_bytes",
                "metadata_calls",
                "touched_parts",
                "legacy_touched_parts",
                "identity_lock_calls",
                "cache_hits",
                "cache_misses",
                "cache_coalesced",
                "cache_bypasses",
                "cache_hits_with_identity_rpc",
                "cache_hits_without_identity_rpc",
                "server_samples",
                "reader_samples",
            ):
                setattr(totals, name, getattr(totals, name) + getattr(bucket, name))
            for index, count in enumerate(bucket.server_histogram):
                totals.server_histogram[index] += count
            for index, count in enumerate(bucket.reader_histogram):
                totals.reader_histogram[index] += count
        now_index = int(now_ts // self.bucket_seconds)
        settled_from_outside_window = 0
        for index, bucket in scope.buckets.items():
            distance = now_index - index
            for age_index, count in enumerate(bucket.settled_start_ages):
                if not count:
                    continue
                age = age_index - self.bucket_count
                # start bucket = finish bucket - age; inside the snapshot
                # window only when cutoff <= start <= now_index.
                if age < -distance or age > self.bucket_count - 1 - distance:
                    settled_from_outside_window += count
        now_dt = self._now()
        window_start = max(self.started_at, now_dt - timedelta(seconds=self.max_age_seconds))
        if scope.buckets:
            oldest_bucket = datetime.fromtimestamp(
                min(scope.buckets) * self.bucket_seconds, tz=timezone.utc
            ).replace(tzinfo=None)
            window_start = max(window_start, oldest_bucket)
        window_start = max(window_start, scope.created_at)
        window_start = min(window_start, now_dt)
        recent = [
            {k: v for k, v in item.items() if not k.startswith("_")}
            for item in list(scope.recent)[-self.max_recent :]
        ]
        coverage = "full"
        coverage_reason: str | None = None
        if active_untracked > 0:
            coverage = "partial"
            coverage_reason = "active_untracked_requests"
        elif record is not None and (record.evicted or record.untracked):
            coverage = "partial"
            coverage_reason = (
                "scope_evicted_in_window"
                if record.evicted
                else "scope_untracked_in_window"
            )
        elif loss_dropped_recent:
            coverage = "unknown"
            coverage_reason = "loss_records_dropped_in_window"
        return {
            "scope": {"library_id": scope.library_id, "account_id": scope.account_id},
            "process_local": True,
            "shared_across_workers": False,
            "coverage": coverage,
            "coverage_reason": coverage_reason,
            "tracked": True,
            "active_untracked_requests": active_untracked,
            "evicted_scopes": self.evicted_scopes,
            "untracked_requests": self.untracked_requests,
            "scope_evicted_in_window": record.evicted if record is not None else 0,
            "scope_untracked_in_window": record.untracked if record is not None else 0,
            "process_history": self._process_history(),
            "observed_since": utc_iso(window_start),
            "updated_at": utc_iso(scope.updated_at),
            "window_seconds": self.max_age_seconds,
            "summary": self._summary(
                started_in_window=totals.started,
                settled_from_outside_window=settled_from_outside_window,
                active=scope.active + active_untracked,
                completed=totals.completed,
                cancelled=totals.cancelled,
                failed=totals.failed,
                rejected_requests=totals.rejected_requests,
                metadata_only_requests=totals.metadata_only_requests,
                bytes_sent=totals.bytes_sent,
                bytes_expected=totals.bytes_expected,
                reader_bytes=totals.reader_bytes,
                upstream_media_bytes=totals.upstream_media_bytes,
                metadata_calls=totals.metadata_calls,
                touched_parts=totals.touched_parts,
                legacy_touched_parts=totals.legacy_touched_parts,
                identity_lock_calls=totals.identity_lock_calls,
                cache_hits=totals.cache_hits,
                cache_misses=totals.cache_misses,
                cache_coalesced=totals.cache_coalesced,
                cache_bypasses=totals.cache_bypasses,
                cache_hits_with_identity_rpc=totals.cache_hits_with_identity_rpc,
                cache_hits_without_identity_rpc=totals.cache_hits_without_identity_rpc,
                server_histogram=totals.server_histogram,
                server_samples=totals.server_samples,
                reader_histogram=totals.reader_histogram,
                reader_samples=totals.reader_samples,
                last_media_at=scope.last_media_at,
                last_metadata_at=scope.last_metadata_at,
                last_error=scope.last_error,
            ),
            "recent": recent,
            "technical": dict(TECHNICAL_INFO),
            "limits": self._limits(),
        }
