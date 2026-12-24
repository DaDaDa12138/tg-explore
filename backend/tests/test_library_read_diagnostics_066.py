"""066: read diagnostics window semantics, scope-local coverage and shared histogram fixtures.

These tests pin the cross-bucket contract: a request is *started* only in the
bucket where it began and *settled* only in the bucket where it finished.
When the start bucket has already rolled out of the window, the outcome must
still be counted once in the finish bucket, and the missing start must be
reported explicitly rather than silently inventing a second start.

067 note: settled_from_outside_window is evaluated against the *snapshot*
window (settled in window AND start bucket outside the current window), so
the assertion at the snapshot-window boundary below changed from 0 to 1.
"""

from __future__ import annotations

from datetime import datetime, timezone

from app.library.read_diagnostics import ReadDiagnostics


def _iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).replace(tzinfo=None).isoformat() + "Z"


def _clocked(*, max_age: int = 600, max_scopes: int = 64, max_loss_scopes: int | None = None):
    wall = [1_700_000_400.0]
    mono = [100.0]
    kwargs = dict(
        max_age_seconds=max_age,
        max_scopes=max_scopes,
        clock=lambda: wall[0],
        monotonic=lambda: mono[0],
    )
    if max_loss_scopes is not None:
        kwargs["max_loss_scopes"] = max_loss_scopes
    return ReadDiagnostics(**kwargs), wall, mono


def _media(
    diagnostics: ReadDiagnostics,
    wall: list[float],
    mono: list[float],
    *,
    library_id: int = 1,
    account_id: int = 2,
    server_ms: float | None = None,
    reader_ms: float | None = None,
    status: str = "complete",
    sent: int = 10,
    expected: int = 10,
    error_code: str | None = None,
):
    base = 100.0
    mono[0] = base
    obs = diagnostics.begin_media(
        library_id, account_id, range_start=0, range_end=max(1, expected)
    )
    if error_code:
        obs.fail(error_code)
    if server_ms is not None:
        mono[0] = base + server_ms / 1000.0
        obs.mark_server_first_body()
    if reader_ms is not None:
        mono[0] = base + reader_ms / 1000.0
        obs.mark_reader_first_chunk()
    obs.finish(status, sent_bytes=sent, expected_bytes=expected)
    return obs


def test_start_bucket_expiry_keeps_settled_outcome_then_finish_bucket_expires():
    diagnostics, wall, mono = _clocked()
    obs = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    wall[0] += 300
    obs.finish("complete", sent_bytes=10, expected_bytes=10)

    summary = diagnostics.snapshot(1, 2)["summary"]
    assert summary["started_in_window"] == 1
    assert summary["settled_in_window"] == 1
    assert summary["settled_from_outside_window"] == 0
    assert summary["media_requests"] == 1
    assert summary["completed"] == 1
    assert summary["active"] == 0
    assert summary["bytes_sent"] == 10

    wall[0] += 300  # the start bucket leaves the window, the finish bucket stays
    summary = diagnostics.snapshot(1, 2)["summary"]
    assert summary["started_in_window"] == 0
    assert summary["media_requests"] == 0
    assert summary["settled_in_window"] == 1
    # snapshot-window semantics (067): the settlement is still inside the
    # window while its start bucket is now outside it.
    assert summary["settled_from_outside_window"] == 1
    assert summary["completed"] == 1
    assert summary["bytes_sent"] == 10
    assert summary["active"] == 0

    wall[0] += 300  # the finish bucket leaves too
    summary = diagnostics.snapshot(1, 2)["summary"]
    assert summary["started_in_window"] == 0
    assert summary["settled_in_window"] == 0
    assert summary["completed"] == 0
    assert summary["bytes_sent"] == 0


def test_failed_and_cancelled_are_settled_in_finish_bucket_independently():
    diagnostics, wall, mono = _clocked()
    failed = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    cancelled = diagnostics.begin_media(1, 2, range_start=10, range_end=20)
    wall[0] += 300
    failed.fail("read_failed")
    failed.finish("failed", expected_bytes=10)
    cancelled.finish("cancelled", expected_bytes=10)

    summary = diagnostics.snapshot(1, 2)["summary"]
    assert summary["started_in_window"] == 2
    assert summary["settled_in_window"] == 2
    assert summary["failed"] == 1
    assert summary["cancelled"] == 1
    assert summary["completed"] == 0
    assert summary["active"] == 0

    wall[0] += 300
    summary = diagnostics.snapshot(1, 2)["summary"]
    assert summary["started_in_window"] == 0
    assert summary["settled_in_window"] == 2
    assert summary["failed"] == 1
    assert summary["cancelled"] == 1

    wall[0] += 300
    summary = diagnostics.snapshot(1, 2)["summary"]
    assert summary["settled_in_window"] == 0


def test_duplicate_finish_and_same_bucket_do_not_double_count():
    diagnostics, wall, mono = _clocked()
    obs = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    obs.finish("complete", sent_bytes=10, expected_bytes=10)
    obs.finish("failed", sent_bytes=99, expected_bytes=99)
    obs.finish("cancelled", expected_bytes=10)

    summary = diagnostics.snapshot(1, 2)["summary"]
    assert summary["started_in_window"] == 1
    assert summary["settled_in_window"] == 1
    assert summary["completed"] == 1
    assert summary["failed"] == 0
    assert summary["cancelled"] == 0
    assert summary["bytes_sent"] == 10
    assert summary["bytes_expected"] == 10
    assert summary["active"] == 0


def test_request_longer_than_the_window_is_settled_once_outside_the_started_count():
    diagnostics, wall, mono = _clocked()
    obs = diagnostics.begin_media(1, 2, range_start=0, range_end=10)

    wall[0] += 25 * 3600
    summary = diagnostics.snapshot(1, 2)["summary"]
    assert summary["active"] == 1
    assert summary["started_in_window"] == 0
    assert summary["settled_in_window"] == 0

    obs.finish("complete", sent_bytes=10, expected_bytes=10)
    summary = diagnostics.snapshot(1, 2)["summary"]
    assert summary["active"] == 0
    assert summary["started_in_window"] == 0
    assert summary["settled_in_window"] == 1
    assert summary["settled_from_outside_window"] == 1
    assert summary["completed"] == 1

    wall[0] += 601
    summary = diagnostics.snapshot(1, 2)["summary"]
    assert summary["active"] == 0
    assert summary["settled_in_window"] == 0


def test_clock_rollback_resets_window_and_keeps_observed_since_and_active_truthful():
    diagnostics, wall, mono = _clocked()
    done = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    done.finish("complete", sent_bytes=10, expected_bytes=10)
    active = diagnostics.begin_media(1, 2, range_start=10, range_end=20)

    wall[0] -= 900
    snapshot = diagnostics.snapshot(1, 2)
    assert snapshot["summary"]["started_in_window"] == 0
    assert snapshot["summary"]["settled_in_window"] == 0
    assert snapshot["summary"]["active"] == 1
    assert snapshot["recent"] == []
    assert snapshot["observed_since"] == _iso(wall[0])
    assert snapshot["observed_since"] <= _iso(wall[0])

    active.finish("complete", sent_bytes=10, expected_bytes=10)
    summary = diagnostics.snapshot(1, 2)["summary"]
    assert summary["active"] == 0
    assert summary["started_in_window"] == 0
    assert summary["settled_in_window"] == 1
    assert summary["settled_from_outside_window"] == 1


def test_rejected_and_metadata_are_independent_of_started_and_settled():
    diagnostics, wall, mono = _clocked()
    diagnostics.record_rejected(1, 2, error_code="invalid_range")
    diagnostics.record_metadata(1, 2, "PROPFIND")

    summary = diagnostics.snapshot(1, 2)["summary"]
    assert summary["rejected_requests"] == 1
    assert summary["metadata_only_requests"] == 1
    assert summary["started_in_window"] == 0
    assert summary["settled_in_window"] == 0
    assert summary["media_requests"] == 0
    assert summary["failed"] == 0
    assert summary["active"] == 0

    wall[0] += 601
    summary = diagnostics.snapshot(1, 2)["summary"]
    assert summary["rejected_requests"] == 0
    assert summary["metadata_only_requests"] == 0


def test_eviction_coverage_is_scope_local_and_expires_with_window():
    diagnostics, wall, mono = _clocked(max_scopes=2)
    first = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    first.finish("complete", sent_bytes=10, expected_bytes=10)
    second = diagnostics.begin_media(3, 4, range_start=0, range_end=10)
    second.finish("complete", sent_bytes=10, expected_bytes=10)
    wall[0] += 1
    third = diagnostics.begin_media(5, 6, range_start=0, range_end=10)
    third.finish("complete", sent_bytes=10, expected_bytes=10)

    assert diagnostics.evicted_scopes == 1
    evicted = diagnostics.snapshot(1, 2)
    untouched = diagnostics.snapshot(3, 4)
    current = diagnostics.snapshot(5, 6)
    assert evicted["coverage"] == "partial"
    assert evicted["coverage_reason"] == "scope_evicted_in_window"
    assert evicted["scope_evicted_in_window"] == 1
    assert evicted["summary"]["started_in_window"] == 0
    assert untouched["coverage"] == "full"
    assert untouched["coverage_reason"] is None
    assert untouched["scope_evicted_in_window"] == 0
    assert untouched["summary"]["started_in_window"] == 1
    assert current["coverage"] == "full"
    assert untouched["process_history"]["evicted_scopes"] == 1
    assert untouched["evicted_scopes"] == 1

    wall[0] += 601
    recovered = diagnostics.snapshot(1, 2)
    assert recovered["coverage"] == "full"
    assert recovered["scope_evicted_in_window"] == 0
    assert recovered["process_history"]["evicted_scopes"] == 1


def test_untracked_coverage_is_scope_local_and_ttl_bounded():
    diagnostics, wall, mono = _clocked(max_scopes=1)
    pinned = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    detached = diagnostics.begin_media(3, 4, range_start=0, range_end=10)

    pinned_snapshot = diagnostics.snapshot(1, 2)
    assert pinned_snapshot["coverage"] == "full"
    assert pinned_snapshot["summary"]["active"] == 1
    untracked = diagnostics.snapshot(3, 4)
    assert untracked["coverage"] == "untracked"
    assert untracked["tracked"] is False
    assert untracked["coverage_reason"] == "active_untracked_requests"
    assert untracked["summary"]["active"] == 1
    assert untracked["summary"]["started_in_window"] == 0
    assert untracked["scope_untracked_in_window"] == 1
    assert untracked["process_history"]["untracked_requests"] == 1

    detached.finish("complete", sent_bytes=10, expected_bytes=10)
    untracked = diagnostics.snapshot(3, 4)
    assert untracked["coverage"] == "partial"
    assert untracked["coverage_reason"] == "scope_untracked_in_window"
    assert untracked["summary"]["active"] == 0
    assert untracked["summary"]["started_in_window"] == 0
    assert untracked["scope_untracked_in_window"] == 1

    pinned.finish("complete", sent_bytes=10, expected_bytes=10)
    wall[0] += 601
    recovered = diagnostics.snapshot(3, 4)
    assert recovered["coverage"] == "full"
    assert recovered["scope_untracked_in_window"] == 0
    assert recovered["process_history"]["untracked_requests"] == 1


def test_loss_records_are_bounded_when_all_scopes_are_active():
    diagnostics, wall, mono = _clocked(max_scopes=1, max_loss_scopes=8)
    pinned = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    observations = [
        diagnostics.begin_media(3, account, range_start=0, range_end=10)
        for account in range(10, 40)
    ]
    assert len(diagnostics._losses) <= 8
    assert diagnostics.loss_records_dropped >= 22
    assert diagnostics.untracked_requests == 30
    newest = diagnostics.snapshot(3, 39)
    assert newest["coverage"] in {"untracked", "partial"}
    assert newest["tracked"] is False

    for obs in observations:
        obs.finish("complete", sent_bytes=10, expected_bytes=10)
    pinned.finish("complete", sent_bytes=10, expected_bytes=10)
    assert diagnostics.snapshot(3, 39)["coverage"] in {"partial", "full"}


def test_snapshot_never_evicts_data_bearing_scopes():
    diagnostics, wall, mono = _clocked(max_scopes=2)
    for library_id in (1, 3):
        obs = diagnostics.begin_media(library_id, 2, range_start=0, range_end=10)
        obs.finish("complete", sent_bytes=10, expected_bytes=10)
    for library_id in range(10, 30):
        diagnostics.snapshot(library_id, 2)
    assert len(diagnostics._scopes) == 2
    assert diagnostics.evicted_scopes == 0
    assert diagnostics.snapshot(1, 2)["summary"]["started_in_window"] == 1
    assert diagnostics.snapshot(3, 2)["summary"]["started_in_window"] == 1


def test_observed_since_is_never_earlier_than_window_or_later_than_now():
    diagnostics, wall, mono = _clocked()
    wall[0] += 3600
    snapshot = diagnostics.snapshot(9, 9)
    assert snapshot["observed_since"] == _iso(wall[0] - 600)


def test_shared_histogram_fixtures_are_feasible_for_p95_only_and_both_overflow():
    diagnostics, wall, mono = _clocked()
    for _ in range(94):
        _media(diagnostics, wall, mono, server_ms=50)
    for _ in range(6):
        _media(diagnostics, wall, mono, server_ms=60_001)
    percentile = diagnostics.snapshot(1, 2)["summary"]["server_first_body_ms"]
    assert percentile == {
        "samples": 100,
        "p50": 50.0,
        "p95": 60001.0,
        "method": "fixed-histogram-overflow",
        "p50_overflow": False,
        "p95_overflow": True,
        "overflow_samples": 6,
    }

    both, both_wall, both_mono = _clocked()
    for _ in range(40):
        _media(both, both_wall, both_mono, server_ms=200)
    for _ in range(60):
        _media(both, both_wall, both_mono, server_ms=60_001)
    percentile = both.snapshot(1, 2)["summary"]["server_first_body_ms"]
    assert percentile["samples"] == 100
    assert percentile["p50"] == 60001.0
    assert percentile["p95"] == 60001.0
    assert percentile["p50_overflow"] is True
    assert percentile["p95_overflow"] is True
    assert percentile["overflow_samples"] == 60
    assert percentile["method"] == "fixed-histogram-overflow"


def test_60000_is_finite_upper_bound_and_60001_overflows():
    diagnostics, wall, mono = _clocked()
    for _ in range(20):
        _media(diagnostics, wall, mono, server_ms=60_000)
    percentile = diagnostics.snapshot(1, 2)["summary"]["server_first_body_ms"]
    assert percentile["samples"] == 20
    assert percentile["p50"] == 60000.0
    assert percentile["p95"] == 60000.0
    assert percentile["p50_overflow"] is False
    assert percentile["p95_overflow"] is False
    assert percentile["overflow_samples"] == 0
    assert percentile["method"] == "fixed-histogram-upper-bound"

    overflow, overflow_wall, overflow_mono = _clocked()
    for _ in range(20):
        _media(overflow, overflow_wall, overflow_mono, server_ms=60_001)
    percentile = overflow.snapshot(1, 2)["summary"]["server_first_body_ms"]
    assert percentile["p50"] == 60001.0
    assert percentile["p95"] == 60001.0
    assert percentile["p50_overflow"] is True
    assert percentile["p95_overflow"] is True
    assert percentile["overflow_samples"] == 20
    assert percentile["method"] == "fixed-histogram-overflow"


def test_insufficient_samples_report_null_percentiles():
    diagnostics, wall, mono = _clocked()
    for _ in range(19):
        _media(diagnostics, wall, mono, server_ms=8)
    percentile = diagnostics.snapshot(1, 2)["summary"]["server_first_body_ms"]
    assert percentile["samples"] == 19
    assert percentile["p50"] == 10.0
    assert percentile["p95"] is None
    assert percentile["p95_overflow"] is False

    few, few_wall, few_mono = _clocked()
    for _ in range(4):
        _media(few, few_wall, few_mono, server_ms=8)
    percentile = few.snapshot(1, 2)["summary"]["server_first_body_ms"]
    assert percentile["samples"] == 4
    assert percentile["p50"] is None
    assert percentile["p95"] is None
