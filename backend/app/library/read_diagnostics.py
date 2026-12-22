"""Bounded, process-local read diagnostics for the library WebDAV path.

The collector intentionally keeps only aggregate counters, a fixed histogram
and a small ring of recent requests.  It never stores media paths, document
ids, tokens or response bodies.  Metrics belong to one process; a restarted
worker starts with an empty window and multiple workers do not share values.
"""
from __future__ import annotations

import time
from collections import OrderedDict, deque
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict

from app.utils import now, utc_iso

MAX_SCOPES = 64
MAX_RECENT = 20
MAX_AGE_SECONDS = 24 * 60 * 60
HIST_BUCKETS_MS = (1, 2, 5, 10, 20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 30000, 60000)
MIN_P50_SAMPLES = 5
MIN_P95_SAMPLES = 20
TECHNICAL_INFO = {
    "planner_engine": "python",
    "range_planning": "local-first",
    "cache_namespace": "library/account/version/part/chunk/document",
    "metadata_cache": "MessageCache",
    "coalescing": "ChunkCache singleflight",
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


class ReadDiagnosticFirstByte(BaseModel):
    model_config = ConfigDict(extra="forbid")
    samples: int
    p50: float | None
    p95: float | None


class ReadDiagnosticSummary(BaseModel):
    model_config = ConfigDict(extra="forbid")
    media_requests: int
    active: int
    completed: int
    cancelled: int
    failed: int
    rejected_requests: int
    metadata_only_requests: int
    bytes_sent: int
    bytes_expected: int
    upstream_media_bytes: int
    metadata_calls: int
    cache: ReadDiagnosticCache
    first_byte_ms: ReadDiagnosticFirstByte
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
    upstream_bytes: int
    metadata_calls: int
    cache_hits: int
    cache_misses: int
    cache_coalesced: int
    cache_bypasses: int
    first_byte_ms: float | None
    error_code: str | None


class ReadDiagnosticsLimits(BaseModel):
    model_config = ConfigDict(extra="forbid")
    max_scopes: int
    max_recent: int
    max_age_seconds: int


class ReadDiagnosticsResponse(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope: ReadDiagnosticScope
    process_local: bool
    shared_across_workers: bool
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
    if "another account" in text or "another channel" in text or "channel" in text:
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
    ):
        return "invalid_range"
    if "short" in text or "no data" in text or "ended at" in text:
        return "short_read"
    if "document" in text or "belongs to another" in text or "expected document" in text:
        return "identity_changed"
    if "not connected" in text or "no sender" in text:
        return "account_unavailable"
    if "cache" in text or "disk" in text:
        return "cache_unavailable"
    if isinstance(exc, TimeoutError) or "timeout" in text or "timed out" in text:
        return "upstream_timeout"
    return "read_failed"


@dataclass
class _Scope:
    library_id: int
    account_id: int
    created_at: datetime = field(default_factory=now)
    updated_at: datetime = field(default_factory=now)
    last_seen_monotonic: float = field(default_factory=time.monotonic)
    media_requests: int = 0
    active: int = 0
    completed: int = 0
    cancelled: int = 0
    failed: int = 0
    rejected_requests: int = 0
    metadata_only_requests: int = 0
    bytes_sent: int = 0
    bytes_expected: int = 0
    upstream_media_bytes: int = 0
    metadata_calls: int = 0
    cache_hits: int = 0
    cache_misses: int = 0
    cache_coalesced: int = 0
    cache_bypasses: int = 0
    histogram: list[int] = field(default_factory=lambda: [0] * len(HIST_BUCKETS_MS))
    first_byte_samples: int = 0
    last_media_at: datetime | None = None
    last_metadata_at: datetime | None = None
    last_error: str | None = None
    recent: deque[dict[str, Any]] = field(default_factory=lambda: deque(maxlen=MAX_RECENT))


class ReadObservation:
    """Per-request accumulator; call :meth:`finish` exactly once."""

    __slots__ = (
        "diagnostics",
        "scope",
        "record",
        "started_monotonic",
        "first_byte_seconds",
        "upstream_bytes",
        "metadata_calls",
        "cache_hits",
        "cache_misses",
        "cache_coalesced_count",
        "cache_bypasses_count",
        "error_code",
        "_finished",
    )

    def __init__(self, diagnostics: "ReadDiagnostics", scope: _Scope, record: dict[str, Any]) -> None:
        self.diagnostics = diagnostics
        self.scope = scope
        self.record = record
        self.started_monotonic = time.monotonic()
        self.first_byte_seconds: float | None = None
        self.upstream_bytes = 0
        self.metadata_calls = 0
        self.cache_hits = 0
        self.cache_misses = 0
        self.cache_coalesced_count = 0
        self.cache_bypasses_count = 0
        self.error_code: str | None = None
        self._finished = False

    def mark_first_byte(self) -> None:
        if self.first_byte_seconds is None:
            self.first_byte_seconds = max(0.0, time.monotonic() - self.started_monotonic)

    def note_upstream(self, size: int) -> None:
        if size > 0:
            self.upstream_bytes += int(size)

    def note_metadata_call(self) -> None:
        self.metadata_calls += 1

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

    def finish(self, status: str, *, sent_bytes: int = 0, expected_bytes: int = 0) -> None:
        if self._finished:
            return
        self._finished = True
        self.diagnostics._finish(self, status, sent_bytes=sent_bytes, expected_bytes=expected_bytes)


class ReadDiagnostics:
    """Process-local, bounded diagnostics keyed by (library_id, account_id)."""

    def __init__(
        self,
        *,
        max_scopes: int = MAX_SCOPES,
        max_recent: int = MAX_RECENT,
        max_age_seconds: int = MAX_AGE_SECONDS,
    ) -> None:
        self.max_scopes = max(1, int(max_scopes))
        self.max_recent = max(1, int(max_recent))
        self.max_age_seconds = max(60, int(max_age_seconds))
        self._scopes: OrderedDict[tuple[int, int], _Scope] = OrderedDict()
        self._sequence = 0
        self.started_at = now()

    def _prune(self) -> None:
        cutoff = time.monotonic() - self.max_age_seconds
        stale = [key for key, scope in self._scopes.items() if scope.last_seen_monotonic < cutoff]
        for key in stale:
            self._scopes.pop(key, None)
        while len(self._scopes) > self.max_scopes:
            self._scopes.popitem(last=False)

    def _scope(self, library_id: int, account_id: int) -> _Scope:
        self._prune()
        key = (int(library_id), int(account_id))
        scope = self._scopes.get(key)
        if scope is None:
            scope = _Scope(
                library_id=key[0],
                account_id=key[1],
                recent=deque(maxlen=self.max_recent),
            )
            self._scopes[key] = scope
        else:
            self._scopes.move_to_end(key)
        scope.last_seen_monotonic = time.monotonic()
        scope.updated_at = now()
        return scope

    def begin_media(
        self,
        library_id: int,
        account_id: int,
        *,
        range_start: int,
        range_end: int,
        source: str = "webdav",
    ) -> ReadObservation:
        scope = self._scope(library_id, account_id)
        self._sequence += 1
        record: dict[str, Any] = {
            "id": self._sequence,
            "started_at": utc_iso(now()),
            "finished_at": None,
            "kind": "media",
            "source": source,
            "range_start": int(range_start),
            "range_end": int(range_end),
            "status": "active",
            "sent_bytes": 0,
            "expected_bytes": int(max(0, range_end - range_start)),
            "upstream_bytes": 0,
            "metadata_calls": 0,
            "cache_hits": 0,
            "cache_misses": 0,
            "cache_coalesced": 0,
            "cache_bypasses": 0,
            "first_byte_ms": None,
            "error_code": None,
        }
        scope.recent.append(record)
        scope.media_requests += 1
        scope.active += 1
        scope.last_media_at = now()
        return ReadObservation(self, scope, record)

    def _finish(self, observation: ReadObservation, status: str, *, sent_bytes: int, expected_bytes: int) -> None:
        scope = observation.scope
        scope.active = max(0, scope.active - 1)
        if status == "complete":
            scope.completed += 1
        elif status == "cancelled":
            scope.cancelled += 1
        else:
            scope.failed += 1
        sent = max(0, int(sent_bytes))
        expected = max(0, int(expected_bytes))
        scope.bytes_sent += sent
        scope.bytes_expected += expected
        scope.upstream_media_bytes += observation.upstream_bytes
        scope.metadata_calls += observation.metadata_calls
        scope.cache_hits += observation.cache_hits
        scope.cache_misses += observation.cache_misses
        scope.cache_coalesced += observation.cache_coalesced_count
        scope.cache_bypasses += observation.cache_bypasses_count
        if observation.first_byte_seconds is not None:
            first_ms = observation.first_byte_seconds * 1000.0
            bucket = len(HIST_BUCKETS_MS) - 1
            for index, upper in enumerate(HIST_BUCKETS_MS):
                if first_ms <= upper:
                    bucket = index
                    break
            scope.histogram[bucket] += 1
            scope.first_byte_samples += 1
        if observation.error_code:
            scope.last_error = observation.error_code
        scope.updated_at = now()
        scope.last_seen_monotonic = time.monotonic()
        observation.record.update(
            {
                "finished_at": utc_iso(now()),
                "status": status,
                "sent_bytes": sent,
                "expected_bytes": expected,
                "upstream_bytes": observation.upstream_bytes,
                "metadata_calls": observation.metadata_calls,
                "cache_hits": observation.cache_hits,
                "cache_misses": observation.cache_misses,
                "cache_coalesced": observation.cache_coalesced_count,
                "cache_bypasses": observation.cache_bypasses_count,
                "first_byte_ms": (
                    round(observation.first_byte_seconds * 1000.0, 3)
                    if observation.first_byte_seconds is not None
                    else None
                ),
                "error_code": observation.error_code,
            }
        )

    def record_metadata(self, library_id: int, account_id: int, method: str) -> None:
        scope = self._scope(library_id, account_id)
        scope.metadata_only_requests += 1
        scope.last_metadata_at = now()
        scope.updated_at = now()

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
        scope = self._scope(library_id, account_id)
        self._sequence += 1
        scope.rejected_requests += 1
        scope.last_error = error_code
        scope.updated_at = now()
        scope.recent.append(
            {
                "id": self._sequence,
                "started_at": utc_iso(now()),
                "finished_at": utc_iso(now()),
                "kind": "media",
                "source": source,
                "range_start": int(range_start),
                "range_end": int(range_end),
                "status": "failed",
                "sent_bytes": 0,
                "expected_bytes": int(max(0, range_end - range_start)),
                "upstream_bytes": 0,
                "metadata_calls": 0,
                "cache_hits": 0,
                "cache_misses": 0,
                "cache_coalesced": 0,
                "cache_bypasses": 0,
                "first_byte_ms": None,
                "error_code": error_code,
            }
        )

    @staticmethod
    def _percentile(scope: _Scope, fraction: float) -> float | None:
        total = scope.first_byte_samples
        if total <= 0:
            return None
        target = max(1, int((total * fraction) + 0.999999))
        cumulative = 0
        for index, count in enumerate(scope.histogram):
            cumulative += count
            if cumulative >= target:
                return float(HIST_BUCKETS_MS[index])
        return float(HIST_BUCKETS_MS[-1])

    def snapshot(self, library_id: int, account_id: int) -> dict[str, Any]:
        self._prune()
        key = (int(library_id), int(account_id))
        scope = self._scopes.get(key)
        if scope is None:
            return {
                "scope": {"library_id": key[0], "account_id": key[1]},
                "process_local": True,
                "shared_across_workers": False,
                "observed_since": utc_iso(self.started_at),
                "updated_at": None,
                "window_seconds": int((now() - self.started_at).total_seconds()),
                "summary": {
                    "media_requests": 0,
                    "active": 0,
                    "completed": 0,
                    "cancelled": 0,
                    "failed": 0,
                    "rejected_requests": 0,
                    "metadata_only_requests": 0,
                    "bytes_sent": 0,
                    "bytes_expected": 0,
                    "upstream_media_bytes": 0,
                    "metadata_calls": 0,
                    "cache": {"hits": 0, "misses": 0, "coalesced": 0, "bypasses": 0},
                    "first_byte_ms": {"samples": 0, "p50": None, "p95": None},
                    "last_media_at": None,
                    "last_metadata_at": None,
                    "last_error": None,
                },
                "recent": [],
                "technical": dict(TECHNICAL_INFO),
                "limits": {
                    "max_scopes": self.max_scopes,
                    "max_recent": self.max_recent,
                    "max_age_seconds": self.max_age_seconds,
                },
            }
        samples = scope.first_byte_samples
        p50 = self._percentile(scope, 0.50) if samples >= MIN_P50_SAMPLES else None
        p95 = self._percentile(scope, 0.95) if samples >= MIN_P95_SAMPLES else None
        return {
            "scope": {"library_id": scope.library_id, "account_id": scope.account_id},
            "process_local": True,
            "shared_across_workers": False,
            "observed_since": utc_iso(scope.created_at),
            "updated_at": utc_iso(scope.updated_at),
            "window_seconds": int((now() - scope.created_at).total_seconds()),
            "summary": {
                "media_requests": scope.media_requests,
                "active": scope.active,
                "completed": scope.completed,
                "cancelled": scope.cancelled,
                "failed": scope.failed,
                "rejected_requests": scope.rejected_requests,
                "metadata_only_requests": scope.metadata_only_requests,
                "bytes_sent": scope.bytes_sent,
                "bytes_expected": scope.bytes_expected,
                "upstream_media_bytes": scope.upstream_media_bytes,
                "metadata_calls": scope.metadata_calls,
                "cache": {
                    "hits": scope.cache_hits,
                    "misses": scope.cache_misses,
                    "coalesced": scope.cache_coalesced,
                    "bypasses": scope.cache_bypasses,
                },
                "first_byte_ms": {"samples": samples, "p50": p50, "p95": p95},
                "last_media_at": utc_iso(scope.last_media_at),
                "last_metadata_at": utc_iso(scope.last_metadata_at),
                "last_error": scope.last_error,
            },
            "recent": [dict(item) for item in list(scope.recent)[-self.max_recent :]],
            "technical": dict(TECHNICAL_INFO),
            "limits": {
                "max_scopes": self.max_scopes,
                "max_recent": self.max_recent,
                "max_age_seconds": self.max_age_seconds,
            },
        }
