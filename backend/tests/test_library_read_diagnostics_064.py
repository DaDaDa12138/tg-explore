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
    assert snapshot["summary"]["media_requests"] == 1
    assert snapshot["summary"]["completed"] == 1
    assert snapshot["summary"]["active"] == 0


def test_active_scope_is_not_evicted_when_max_scopes_is_full():
    diagnostics = ReadDiagnostics(max_scopes=1)
    pinned = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    detached = diagnostics.begin_media(3, 4, range_start=0, range_end=10)

    one = diagnostics.snapshot(1, 2)
    assert one["summary"]["media_requests"] == 1
    assert one["summary"]["active"] == 1

    # The second scope cannot displace an active scope. Its counters remain
    # process-local but are deliberately not exposed as another bounded scope.
    two = diagnostics.snapshot(3, 4)
    assert two["summary"]["media_requests"] == 0
    assert two["summary"]["active"] == 0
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
