"""064: rolling windows, active protection and ASGI-visible diagnostics."""

from __future__ import annotations

from app.library.read_diagnostics import ReadDiagnostics


def test_rolling_window_prunes_old_buckets_while_scope_is_active():
    now = [1_700_000_000.0]
    diagnostics = ReadDiagnostics(
        max_age_seconds=600,
        clock=lambda: now[0],
        monotonic=lambda: now[0],
    )
    old = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    old.mark_server_first_body()
    old.finish("complete", sent_bytes=10, expected_bytes=10)

    active = diagnostics.begin_media(1, 2, range_start=10, range_end=20)
    now[0] += 601
    snapshot = diagnostics.snapshot(1, 2)
    assert snapshot["summary"]["media_requests"] == 0
    assert snapshot["summary"]["completed"] == 0
    assert snapshot["summary"]["active"] == 1
    assert snapshot["recent"] == []

    active.mark_server_first_body()
    active.finish("complete", sent_bytes=10, expected_bytes=10)
    snapshot = diagnostics.snapshot(1, 2)
    # The start bucket is already outside the window: the outcome is counted
    # where it settled, without cross-bucket backfill of the start counter.
    assert snapshot["summary"]["started_in_window"] == 0
    assert snapshot["summary"]["settled_in_window"] == 1
    assert snapshot["summary"]["settled_from_outside_window"] == 1
    assert snapshot["summary"]["media_requests"] == 0
    assert snapshot["summary"]["completed"] == 1
    assert snapshot["summary"]["active"] == 0


def test_active_scope_is_not_evicted_when_max_scopes_is_full():
    diagnostics = ReadDiagnostics(max_scopes=1)
    pinned = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    detached = diagnostics.begin_media(3, 4, range_start=0, range_end=10)

    one = diagnostics.snapshot(1, 2)
    assert one["summary"]["media_requests"] == 1
    assert one["summary"]["active"] == 1
    # The pinned scope's own window is intact; another scope's loss is a
    # process-history warning, not a defect of this scope.
    assert one["coverage"] == "full"
    assert one["scope_untracked_in_window"] == 0
    assert one["process_history"]["untracked_requests"] == 1

    # The second scope cannot displace an active scope. Its counters remain
    # process-local but are deliberately not exposed as another bounded scope.
    two = diagnostics.snapshot(3, 4)
    assert two["summary"]["media_requests"] == 0
    assert two["summary"]["active"] == 1
    assert two["coverage"] == "untracked"
    assert two["tracked"] is False
    assert len(diagnostics._scopes) == 1

    pinned.finish("complete", sent_bytes=10, expected_bytes=10)
    detached.finish("complete", sent_bytes=10, expected_bytes=10)
    assert diagnostics.snapshot(1, 2)["summary"]["completed"] == 1
    assert diagnostics.snapshot(3, 4)["summary"]["media_requests"] == 0


def test_asgi_accepted_bytes_drive_sent_and_cache_identity_split():
    diagnostics = ReadDiagnostics()
    obs = diagnostics.begin_media(1, 2, range_start=0, range_end=100)
    obs.mark_reader_first_chunk()
    obs.mark_server_first_body()
    obs.note_reader_bytes(100)
    obs.note_asgi_accepted(40)
    obs.note_asgi_accepted(60)
    obs.note_touched(total=3, legacy=2)
    obs.note_identity_lock_call(2)
    obs.cache_hit()
    obs.cache_hit()
    obs.cache_miss()
    obs.finish("complete", sent_bytes=999, expected_bytes=100)
    snap = diagnostics.snapshot(1, 2)
    summary = snap["summary"]
    assert summary["bytes_sent"] == 100
    assert summary["reader_bytes"] == 100
    assert summary["touched_parts"] == 3
    assert summary["legacy_touched_parts"] == 2
    assert summary["identity_lock_calls"] == 2
    assert summary["cache_hits_with_identity_rpc"] == 2
    assert summary["cache_hits_without_identity_rpc"] == 0
    assert summary["server_first_body_ms"]["samples"] == 1
    assert summary["reader_first_chunk_ms"]["samples"] == 1
    assert snap["recent"][0]["sent_bytes"] == 100
    assert snap["recent"][0]["cache_hits_with_identity_rpc"] == 2


def test_server_first_body_waits_for_asgi_accept_and_buffered_is_not_reader_first():
    diagnostics = ReadDiagnostics()
    obs = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    obs.mark_reader_first_chunk()
    # The response has been read into memory, but ASGI has not accepted the
    # first body frame yet.
    assert diagnostics.snapshot(1, 2)["summary"]["server_first_body_ms"]["samples"] == 0
    obs.mark_server_first_body()
    obs.finish("complete", sent_bytes=10, expected_bytes=10)
    snap = diagnostics.snapshot(1, 2)
    assert snap["summary"]["server_first_body_ms"]["samples"] == 1
    assert snap["summary"]["reader_first_chunk_ms"]["samples"] == 1


def test_last_error_ages_out_with_the_rolling_window():
    now = [1_700_000_000.0]
    diagnostics = ReadDiagnostics(
        max_age_seconds=600,
        clock=lambda: now[0],
        monotonic=lambda: now[0],
    )
    diagnostics.record_rejected(1, 2, error_code="invalid_range")
    assert diagnostics.snapshot(1, 2)["summary"]["last_error"] == "invalid_range"
    now[0] += 601
    assert diagnostics.snapshot(1, 2)["summary"]["last_error"] is None


def test_clock_rollback_clears_rolling_buckets_and_recent():
    now = [1_700_000_000.0]
    diagnostics = ReadDiagnostics(
        max_age_seconds=600,
        clock=lambda: now[0],
        monotonic=lambda: now[0],
    )
    obs = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    obs.mark_server_first_body()
    obs.finish("complete", sent_bytes=10, expected_bytes=10)
    assert diagnostics.snapshot(1, 2)["summary"]["media_requests"] == 1

    now[0] -= 301
    snap = diagnostics.snapshot(1, 2)
    assert snap["summary"]["media_requests"] == 0
    assert snap["summary"]["completed"] == 0
    assert snap["recent"] == []


def test_bucket_boundary_keeps_the_current_bucket():
    now = [1_700_000_400.0]
    diagnostics = ReadDiagnostics(
        max_age_seconds=600,
        clock=lambda: now[0],
        monotonic=lambda: now[0],
    )
    obs = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    obs.finish("complete", sent_bytes=10, expected_bytes=10)
    now[0] += 299
    assert diagnostics.snapshot(1, 2)["summary"]["media_requests"] == 1
    now[0] += 1
    assert diagnostics.snapshot(1, 2)["summary"]["media_requests"] == 1
    now[0] += 300
    assert diagnostics.snapshot(1, 2)["summary"]["media_requests"] == 0


def test_preflight_and_identity_lock_stages_are_recorded_without_payload():
    diagnostics = ReadDiagnostics()
    obs = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    obs.mark_preflight_complete()
    obs.mark_identity_lock_complete()
    obs.finish("failed", expected_bytes=10)
    snap = diagnostics.snapshot(1, 2)
    recent = snap["recent"][0]
    assert recent["preflight_ms"] is not None
    assert recent["identity_lock_ms"] is not None
    assert recent["server_first_body_ms"] is None
    assert recent["sent_bytes"] == 0


def test_stage_timings_use_the_injected_monotonic_clock():
    ticks = [100.0]
    diagnostics = ReadDiagnostics(monotonic=lambda: ticks[0])
    obs = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    ticks[0] += 1.0
    obs.mark_preflight_complete()
    ticks[0] += 0.25
    obs.mark_identity_lock_start()
    ticks[0] += 0.5
    obs.mark_identity_lock_complete()
    ticks[0] += 0.75
    obs.mark_server_first_body()
    obs.finish("complete", expected_bytes=10)
    recent = diagnostics.snapshot(1, 2)["recent"][0]
    assert recent["preflight_ms"] == 1000.0
    assert recent["identity_lock_ms"] == 500.0
    assert recent["server_first_body_ms"] == 2500.0


def test_legacy_sent_bytes_never_represents_accepted_bytes_for_failures():
    diagnostics = ReadDiagnostics()
    obs = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    obs.finish("failed", sent_bytes=9, expected_bytes=10)
    summary = diagnostics.snapshot(1, 2)["summary"]
    assert summary["bytes_sent"] == 0
    assert summary["failed"] == 1


def test_mixed_scope_eviction_prefers_least_recently_used_inactive_scope():
    diagnostics = ReadDiagnostics(max_scopes=2)
    first = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    first.finish("complete", sent_bytes=10, expected_bytes=10)
    second = diagnostics.begin_media(3, 4, range_start=0, range_end=10)
    second.finish("complete", sent_bytes=10, expected_bytes=10)
    # Touch the older scope so the second one becomes the eviction victim.
    diagnostics.record_rejected(1, 2, error_code="invalid_range")
    third = diagnostics.begin_media(5, 6, range_start=0, range_end=10)
    third.finish("complete", sent_bytes=10, expected_bytes=10)

    assert diagnostics.evicted_scopes == 1
    assert diagnostics.snapshot(1, 2)["summary"]["media_requests"] == 1
    assert diagnostics.snapshot(3, 4)["summary"]["media_requests"] == 0
    assert diagnostics.snapshot(3, 4)["coverage"] == "partial"
    assert diagnostics.snapshot(5, 6)["summary"]["media_requests"] == 1


def test_untracked_scope_remains_partial_after_its_request_finishes():
    diagnostics = ReadDiagnostics(max_scopes=1)
    pinned = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    detached = diagnostics.begin_media(3, 4, range_start=0, range_end=10)
    detached.finish("complete", sent_bytes=10, expected_bytes=10)
    snap = diagnostics.snapshot(3, 4)
    assert snap["summary"]["active"] == 0
    assert snap["summary"]["media_requests"] == 0
    assert snap["coverage"] == "partial"
    assert snap["untracked_requests"] == 1
    pinned.finish("complete", sent_bytes=10, expected_bytes=10)


def test_capacity_one_recovers_after_the_pinned_scope_finishes():
    diagnostics = ReadDiagnostics(max_scopes=1)
    pinned = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    detached = diagnostics.begin_media(3, 4, range_start=0, range_end=10)
    detached.finish("complete", sent_bytes=10, expected_bytes=10)
    assert diagnostics.snapshot(3, 4)["coverage"] == "partial"
    assert diagnostics.snapshot(3, 4)["untracked_requests"] == 1
    pinned.finish("complete", sent_bytes=10, expected_bytes=10)

    recovered = diagnostics.begin_media(5, 6, range_start=0, range_end=10)
    recovered.finish("complete", sent_bytes=10, expected_bytes=10)
    snap = diagnostics.snapshot(5, 6)
    assert snap["tracked"] is True
    assert snap["summary"]["media_requests"] == 1
    assert diagnostics.evicted_scopes == 1


def test_histogram_overflow_bucket_is_explicit_at_sixty_seconds():
    def summary_for(value_ms: float):
        now = [1000.0]
        diagnostics = ReadDiagnostics(monotonic=lambda: now[0])
        for _ in range(20):
            obs = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
            now[0] += value_ms / 1000.0
            obs.mark_server_first_body()
            obs.finish("complete", expected_bytes=10)
        return diagnostics.snapshot(1, 2)["summary"]["server_first_body_ms"]

    at_59999 = summary_for(59999)
    assert at_59999["p50"] == 60000.0
    assert at_59999["p95"] == 60000.0
    assert at_59999["p95_overflow"] is False
    assert at_59999["overflow_samples"] == 0

    at_60000 = summary_for(60000)
    assert at_60000["p95"] == 60000.0
    assert at_60000["overflow_samples"] == 0

    over = summary_for(60001)
    assert over["p50"] == 60001.0
    assert over["p95"] == 60001.0
    assert over["p50_overflow"] is True
    assert over["p95_overflow"] is True
    assert over["overflow_samples"] == 20
    assert over["method"] == "fixed-histogram-overflow"

    far = summary_for(90000)
    assert far["p95"] == 60001.0
    assert far["overflow_samples"] == 20
    assert far["method"] == "fixed-histogram-overflow"


def test_observed_since_never_predates_scope_creation_or_oldest_bucket():
    now = [1_700_000_000.0]
    diagnostics = ReadDiagnostics(
        max_age_seconds=600,
        clock=lambda: now[0],
        monotonic=lambda: now[0],
    )
    now[0] += 123
    obs = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    obs.finish("complete", sent_bytes=10, expected_bytes=10)
    snap = diagnostics.snapshot(1, 2)
    expected = "2023-11-14T22:15:23Z"
    assert snap["observed_since"] == expected
    assert snap["observed_since"] != diagnostics.started_at.isoformat()


def test_full_scope_table_evicts_the_oldest_inactive_scope_at_capacity_64():
    diagnostics = ReadDiagnostics(max_scopes=64)
    for library_id in range(1, 65):
        observation = diagnostics.begin_media(
            library_id, 1, range_start=0, range_end=1
        )
        observation.finish("complete", sent_bytes=1, expected_bytes=1)
    assert len(diagnostics._scopes) == 64

    observation = diagnostics.begin_media(65, 1, range_start=0, range_end=1)
    observation.finish("complete", sent_bytes=1, expected_bytes=1)
    assert len(diagnostics._scopes) == 64
    assert diagnostics.evicted_scopes == 1

    newest = diagnostics.snapshot(65, 1)
    assert newest["coverage"] == "full"
    assert newest["tracked"] is True
    assert newest["summary"]["media_requests"] == 1
    assert newest["process_history"]["evicted_scopes"] == 1

    evicted = diagnostics.snapshot(1, 1)
    assert evicted["coverage"] == "partial"
    assert evicted["coverage_reason"] == "scope_evicted_in_window"
    assert evicted["scope_evicted_in_window"] == 1
    assert evicted["summary"]["media_requests"] == 0


def test_begin_and_finish_in_different_buckets_conserve_counts():
    now = [1_700_000_400.0]
    diagnostics = ReadDiagnostics(
        max_age_seconds=600,
        clock=lambda: now[0],
        monotonic=lambda: now[0],
    )
    obs = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    now[0] += 300
    obs.finish("complete", sent_bytes=10, expected_bytes=10)
    snapshot = diagnostics.snapshot(1, 2)
    assert snapshot["summary"]["media_requests"] == 1
    assert snapshot["summary"]["completed"] == 1
    assert snapshot["summary"]["active"] == 0
    assert snapshot["summary"]["bytes_sent"] == 10
    assert snapshot["summary"]["bytes_expected"] == 10
