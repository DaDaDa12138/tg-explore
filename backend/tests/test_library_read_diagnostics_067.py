"""067: snapshot-window settled_from_outside_window and loss-record overflow coverage.

Counterexample 1 (066 audit): with max_age=600, a request started at t=0 and
settled at t=300 still reported settled_from_outside_window=0 at snapshot
t=600 even though its start bucket had left the snapshot window.  The field
is now derived from a bounded per-bucket age histogram of
(finish bucket - start bucket), so it always describes the *snapshot* window:
settled_in_window AND start bucket outside [now_index-buckets+1, now_index].

Counterexample 2 (066 audit): with max_scopes=1/max_loss_scopes=1, evicting a
loss record while an untracked request was still active made the scope
degrade to coverage=full/active=0.  Live untracked requests are now counted
in a separate exact map keyed by scope (bounded by real concurrency), and a
dropped loss record makes coverage conservatively unknown for one window.
"""

from __future__ import annotations

from app.library.read_diagnostics import ReadDiagnostics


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


def test_snapshot_window_boundary_counts_settled_from_outside():
    diagnostics, wall, _ = _clocked()
    obs = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    wall[0] += 300
    obs.finish("complete", sent_bytes=10, expected_bytes=10)

    wall[0] = 1_700_000_400.0 + 599
    summary = diagnostics.snapshot(1, 2)["summary"]
    assert summary["started_in_window"] == 1
    assert summary["settled_in_window"] == 1
    assert summary["settled_from_outside_window"] == 0

    wall[0] += 1  # exactly at t=600 the start bucket leaves the snapshot window
    summary = diagnostics.snapshot(1, 2)["summary"]
    assert summary["started_in_window"] == 0
    assert summary["settled_in_window"] == 1
    assert summary["settled_from_outside_window"] == 1

    wall[0] += 300  # finish bucket leaves too: nothing remains to count
    summary = diagnostics.snapshot(1, 2)["summary"]
    assert summary["settled_in_window"] == 0
    assert summary["settled_from_outside_window"] == 0


def test_long_request_finished_inside_window_counts_once():
    diagnostics, wall, _ = _clocked()
    obs = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    wall[0] += 25 * 3600  # start bucket long gone, finish bucket is current
    obs.finish("complete", sent_bytes=10, expected_bytes=10)
    summary = diagnostics.snapshot(1, 2)["summary"]
    assert summary["settled_in_window"] == 1
    assert summary["settled_from_outside_window"] == 1


def test_loss_record_eviction_keeps_active_untracked_and_marks_unknown():
    diagnostics, wall, _ = _clocked(max_scopes=1, max_loss_scopes=1)
    pinned = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    detached = diagnostics.begin_media(3, 4, range_start=0, range_end=10)
    assert diagnostics.snapshot(3, 4)["coverage"] == "untracked"

    third = diagnostics.begin_media(5, 6, range_start=0, range_end=10)
    assert diagnostics.loss_records_dropped == 1

    snap = diagnostics.snapshot(3, 4)
    assert snap["coverage"] == "untracked"
    assert snap["coverage_reason"] == "active_untracked_requests"
    assert snap["summary"]["active"] == 1
    assert snap["active_untracked_requests"] == 1
    assert snap["scope_untracked_in_window"] == 0

    detached.finish("complete", sent_bytes=10, expected_bytes=10)
    snap = diagnostics.snapshot(3, 4)
    assert snap["summary"]["active"] == 0
    assert snap["active_untracked_requests"] == 0
    assert snap["coverage"] == "unknown"
    assert snap["coverage_reason"] == "loss_records_dropped_in_window"

    never_seen = diagnostics.snapshot(7, 8)
    assert never_seen["coverage"] == "unknown"
    assert never_seen["coverage_reason"] == "loss_records_dropped_in_window"

    third.finish("complete", sent_bytes=10, expected_bytes=10)
    pinned.finish("complete", sent_bytes=10, expected_bytes=10)
    wall[0] += 601
    recovered = diagnostics.snapshot(3, 4)
    assert recovered["coverage"] == "full"
    assert recovered["active_untracked_requests"] == 0


def test_untracked_active_is_exact_across_many_evictions():
    diagnostics, wall, _ = _clocked(max_scopes=1, max_loss_scopes=2)
    pinned = diagnostics.begin_media(1, 2, range_start=0, range_end=10)
    observations = [
        diagnostics.begin_media(3, 100 + index, range_start=0, range_end=10)
        for index in range(10)
    ]
    assert diagnostics.loss_records_dropped >= 8
    for index in range(10):
        snap = diagnostics.snapshot(3, 100 + index)
        assert snap["summary"]["active"] == 1
        assert snap["active_untracked_requests"] == 1
        assert snap["coverage"] == "untracked"
    for observation in observations:
        observation.finish("complete", sent_bytes=10, expected_bytes=10)
    for index in range(10):
        snap = diagnostics.snapshot(3, 100 + index)
        assert snap["summary"]["active"] == 0
        assert snap["active_untracked_requests"] == 0
        assert snap["coverage"] in {"partial", "unknown"}
    pinned.finish("complete", sent_bytes=10, expected_bytes=10)
    wall[0] += 601
    assert diagnostics.snapshot(3, 100)["coverage"] == "full"
