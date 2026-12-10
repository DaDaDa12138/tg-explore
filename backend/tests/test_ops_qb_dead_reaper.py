from __future__ import annotations

import importlib.util
from pathlib import Path

MODULE_PATH = (
    Path(__file__).resolve().parents[2] / "scripts" / "ops" / "qb_dead_reaper.py"
)
spec = importlib.util.spec_from_file_location("qb_dead_reaper", MODULE_PATH)
assert spec and spec.loader
reaper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(reaper)

AT = 1_000_000.0


def torrent(**overrides: object) -> dict[str, object]:
    value: dict[str, object] = {
        "hash": "a" * 40,
        "name": "TEST-001",
        "state": "stalledDL",
        "progress": 0.5,
        "amount_left": 500,
        "size": 1024,
        "num_seeds": 0,
    }
    value.update(overrides)
    return value


def record(**overrides: object) -> dict[str, object]:
    value: dict[str, object] = {
        "since": AT - 3601,
        "last_progress": AT - 3601,
        "amount_left": 1000,
        "progress": 0.4,
    }
    value.update(overrides)
    return value


def test_seedless_swarm_is_reclaimed_after_the_grace() -> None:
    # num_complete == 0 means nobody holds the whole file, so the slot is freed
    # after a short grace instead of the old three-hour stall window.
    item = torrent(num_complete=0)
    remove, reason = reaper.should_delete(item, record(), AT)
    assert remove is True
    assert reason == "swarm-seedless"

    remove, reason = reaper.should_delete(item, record(since=AT - 60), AT)
    assert remove is False
    assert reason == "seedless-grace"


def test_no_seed_stalled_with_live_swarm_keeps_the_stall_window() -> None:
    # The swarm still holds the file, we simply have no connection yet.
    item = torrent(num_complete=4, num_seeds=0)
    remove, reason = reaper.should_delete(item, record(), AT)
    assert remove is True
    assert reason == "no-progress-no-seeds"


def test_slow_torrent_with_seeds_waits_for_hard_timeout() -> None:
    item = torrent(state="downloading", num_seeds=5)
    remove, reason = reaper.should_delete(item, record(), AT)
    assert remove is False
    assert reason == "slow-but-has-seeds"

    remove, reason = reaper.should_delete(
        item,
        record(since=AT - 21601),
        AT,
    )
    assert remove is True
    assert reason == "no-progress-hard-timeout"


def test_queued_torrent_is_not_deleted() -> None:
    remove, reason = reaper.should_delete(
        torrent(state="queuedDL", num_seeds=0),
        record(since=AT - 99999),
        AT,
    )
    assert remove is False
    assert reason == "queued-for-slot"


def test_stopped_torrent_is_not_deleted_by_default(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "INCLUDE_STOPPED", False)
    remove, reason = reaper.should_delete(
        torrent(state="stoppedDL"),
        record(),
        AT,
    )
    assert remove is False
    assert reason == "paused-by-user-or-guard"


def test_stopped_torrent_can_be_included(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "INCLUDE_STOPPED", True)
    remove, reason = reaper.should_delete(
        torrent(state="stoppedDL"),
        record(),
        AT,
    )
    assert remove is True
    assert reason == "no-progress-no-seeds"


def test_progress_resets_timer() -> None:
    assert reaper.progressed(
        record(amount_left=100 * 1024 * 1024),
        torrent(amount_left=90 * 1024 * 1024),
    )
    assert not reaper.progressed(
        record(amount_left=100 * 1024 * 1024),
        torrent(amount_left=100 * 1024 * 1024 - 100 * 1024),
    )


def test_completed_torrent_is_never_deleted() -> None:
    remove, reason = reaper.should_delete(
        torrent(progress=1.0, state="stoppedUP"),
        record(since=AT - 99999),
        AT,
    )
    assert remove is False
    assert reason == "complete"


def test_near_complete_torrent_with_seeds_is_kept(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "KEEP_PROGRESS", 0.90)
    remove, reason = reaper.should_delete(
        torrent(progress=0.999, state="stalledDL", num_seeds=3, num_complete=7),
        record(since=AT - 99999),
        AT,
    )
    assert remove is False
    assert reason == "near-complete-kept"


def test_near_complete_seedless_torrent_is_reclaimed(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "KEEP_PROGRESS", 0.90)
    monkeypatch.setattr(reaper, "HARD_STALL_SECONDS", 21600)
    remove, reason = reaper.should_delete(
        torrent(progress=0.999, state="stalledDL", num_seeds=0, num_complete=0),
        record(since=AT - 21601),
        AT,
    )
    assert remove is True
    assert reason == "near-complete-no-seeds"


def test_near_complete_seedless_torrent_is_kept_while_young(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "KEEP_PROGRESS", 0.90)
    remove, reason = reaper.should_delete(
        torrent(progress=0.999, state="stalledDL", num_seeds=0, num_complete=0),
        record(since=AT - 60),
        AT,
    )
    assert remove is False
    assert reason == "near-complete-kept"


def test_slow_average_below_threshold_is_deleted(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "SLOW_SPEED_BYTES", 50 * 1024)
    item = torrent(state="downloading", progress=0.2, amount_left=90 * 1024 * 1024)
    rec = record(
        first_seen=AT - 2000,
        speed_since=AT - 1801,
        speed_left=100 * 1024 * 1024,
    )
    remove, reason = reaper.slow_delete_reason(item, rec, AT)
    assert remove is True
    assert reason.startswith("slow-average-")


def test_slow_average_above_threshold_is_kept(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "SLOW_SPEED_BYTES", 50 * 1024)
    item = torrent(state="downloading", progress=0.2, amount_left=50 * 1024 * 1024)
    rec = record(
        first_seen=AT - 2000,
        speed_since=AT - 1801,
        speed_left=200 * 1024 * 1024,
    )
    remove, reason = reaper.slow_delete_reason(item, rec, AT)
    assert remove is False
    assert reason == "slow-fast-enough"


def test_slow_high_progress_is_kept(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "SLOW_MAX_PROGRESS", 0.5)
    item = torrent(state="downloading", progress=0.8, amount_left=10 * 1024 * 1024)
    rec = record(
        first_seen=AT - 2000,
        speed_since=AT - 1801,
        speed_left=20 * 1024 * 1024,
    )
    remove, reason = reaper.slow_delete_reason(item, rec, AT)
    assert remove is False
    assert reason == "slow-but-high-progress"


def test_slow_grace_period_prevents_delete(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "SLOW_GRACE_SECONDS", 900)
    item = torrent(state="downloading", progress=0.2, amount_left=90 * 1024 * 1024)
    rec = record(
        first_seen=AT - 100,
        speed_since=AT - 1801,
        speed_left=100 * 1024 * 1024,
    )
    remove, reason = reaper.slow_delete_reason(item, rec, AT)
    assert remove is False
    assert reason == "slow-grace"


def test_slow_queued_torrent_is_never_deleted(monkeypatch) -> None:
    item = torrent(state="queuedDL", progress=0.2, amount_left=90 * 1024 * 1024)
    rec = record(
        first_seen=AT - 9999,
        speed_since=AT - 9999,
        speed_left=100 * 1024 * 1024,
    )
    remove, reason = reaper.slow_delete_reason(item, rec, AT)
    assert remove is False
    assert reason == "slow-skip-state"


def test_refresh_speed_window_after_interval(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "SLOW_SECONDS", 1800)
    rec = {
        "speed_since": AT - 1801,
        "speed_left": 100 * 1024 * 1024,
    }
    item = torrent(state="downloading", progress=0.2, amount_left=90 * 1024 * 1024)
    reaper.refresh_speed_window(rec, item, AT)
    assert rec["speed_since"] == AT
    assert rec["speed_left"] == 90 * 1024 * 1024


def test_magnet_without_metadata_is_reaped_after_the_window() -> None:
    item = torrent(size=0, progress=0.0, amount_left=0, state="metaDL")
    remove, reason = reaper.should_delete(item, record(since=AT - 21601), AT)
    assert remove is True
    assert reason == "no-metadata"

    remove, reason = reaper.should_delete(item, record(since=AT - 7201), AT)
    assert remove is False
    assert reason == "metadata-pending"


def test_magnet_without_metadata_is_kept_while_fetching() -> None:
    item = torrent(size=0, progress=0.0, amount_left=0, state="metaDL")
    remove, reason = reaper.should_delete(item, record(since=AT - 60), AT)
    assert remove is False
    assert reason == "metadata-pending"


def test_paused_blind_magnet_is_reaped_after_the_metadata_window() -> None:
    """A parked magnet can never fetch metadata, so waiting longer is pointless."""
    item = torrent(size=0, amount_left=0, progress=0.0, state="stoppedDL")
    fresh = {"since": AT - 60, "first_seen": AT - 60}
    assert reaper.should_delete(item, fresh, AT) == (False, "paused")
    stale = {"since": AT - 86400, "first_seen": AT - 86400}
    assert reaper.should_delete(item, stale, AT) == (
        True,
        "no-metadata-paused",
    )


def test_blind_magnet_age_uses_qb_added_on_not_a_reset_record() -> None:
    """A rebuilt reaper_state must not make an ancient magnet look new."""
    item = torrent(
        size=0, amount_left=0, progress=0.0, state="stoppedDL", added_on=AT - 86400
    )
    fresh_record = {"since": AT - 60, "first_seen": AT - 60}
    assert reaper.should_delete(item, fresh_record, AT) == (
        True,
        "no-metadata-paused",
    )


def test_paused_magnet_without_metadata_is_not_reaped(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "INCLUDE_STOPPED", True)
    item = torrent(size=0, progress=0.0, amount_left=0, state="stoppedDL")
    remove, reason = reaper.should_delete(item, record(since=AT - 99999), AT)
    assert remove is False
    assert reason == "paused"


def test_queued_magnet_waits_for_the_queue_ttl() -> None:
    # qB never fetches metadata for a queued torrent, so two hours in the queue
    # is not evidence of death: the old rule deleted live magnets here.
    item = torrent(size=0, progress=0.0, amount_left=0, state="queuedDL")
    remove, reason = reaper.should_delete(
        item, record(since=AT - 7201, first_seen=AT - 7201), AT
    )
    assert remove is False
    assert reason == "queued"

    # The queue TTL is measured in weeks, not days: with a single download slot
    # a restore backlog of fifty magnets can wait a long time for its turn.
    inside = AT - reaper.QUEUE_TTL_SECONDS + 1
    remove, reason = reaper.should_delete(
        item, record(since=inside, first_seen=inside), AT
    )
    assert remove is False
    assert reason == "queued"

    expired = AT - reaper.QUEUE_TTL_SECONDS - 1
    remove, reason = reaper.should_delete(
        item, record(since=expired, first_seen=expired), AT
    )
    assert remove is True
    assert reason == "queue-ttl"


def test_paused_torrent_never_hits_the_seedless_rule(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "INCLUDE_STOPPED", True)
    item = torrent(num_complete=0, state="stoppedDL")
    remove, reason = reaper.should_delete(item, record(since=AT - 99999), AT)
    assert remove is True
    assert reason == "no-progress-no-seeds"


def test_stall_clock_restarts_when_a_queued_torrent_starts() -> None:
    rec = record(since=AT - 99999)
    reaper.reset_stall_clock(rec, torrent(state="queuedDL"), AT)
    assert rec["since"] == AT - 99999
    assert rec["inactive_since"] == AT

    reaper.reset_stall_clock(rec, torrent(state="downloading"), AT + 10)
    assert rec["since"] == AT + 10
    assert "inactive_since" not in rec

def test_cold_park_keeps_a_partial_download(monkeypatch) -> None:
    calls: list[tuple[str, str]] = []
    monkeypatch.setattr(reaper, "stop_torrent", lambda h: calls.append(("stop", h)))
    monkeypatch.setattr(
        reaper,
        "delete_torrent",
        lambda h, t, r, **k: calls.append(("delete", h)) or True,
    )
    cold: dict[str, object] = {}
    item = torrent(size=8 * 1024**3, amount_left=4 * 1024**3, progress=0.5)
    outcome = reaper.cold_park("a" * 40, item, "slow-average-1Bps", cold, AT)
    assert outcome == "parked"
    assert calls == [("stop", "a" * 40)]
    entry = cold["a" * 40]
    assert entry["attempts"] == 1
    assert entry["bytes_done"] == 4 * 1024**3
    assert entry["retry_at"] == AT + reaper.COLD_RETRY_SECONDS
    assert entry["state"] == "cold"


def test_cold_park_retries_a_near_complete_torrent_soon(monkeypatch) -> None:
    """Finishing the last megabytes is the cheapest way to free disk."""
    monkeypatch.setattr(reaper, "stop_torrent", lambda h: None)
    monkeypatch.setattr(reaper, "delete_torrent", lambda *a, **k: True)
    cold: dict[str, object] = {}
    item = torrent(size=8 * 1024**3, amount_left=200 * 1024**2, progress=0.97)
    assert reaper.cold_park("b" * 40, item, "frontier-stalled", cold, AT) == "parked"
    entry = cold["b" * 40]
    assert entry["retry_at"] == AT + reaper.NEAR_RETRY_SECONDS
    assert entry["attempts"] == 0
    assert entry["near_retries"] == 1
    # The near-complete budget is finite: after NEAR_MAX_RETRIES the entry
    # falls back to the normal cold timer and burns an attempt.
    for _ in range(reaper.NEAR_MAX_RETRIES):
        reaper.cold_park("b" * 40, item, "frontier-stalled", cold, AT)
    entry = cold["b" * 40]
    assert entry["attempts"] == 1
    assert entry["retry_at"] == AT + reaper.COLD_RETRY_SECONDS


def test_cold_park_deletes_when_nothing_was_downloaded(monkeypatch) -> None:
    deleted: list[str] = []
    monkeypatch.setattr(
        reaper, "delete_torrent", lambda h, t, r, **k: deleted.append(h) or True
    )
    cold: dict[str, object] = {}
    outcome = reaper.cold_park(
        "b" * 40, torrent(size=0, amount_left=0), "queue-ttl", cold, AT
    )
    assert outcome == "deleted"
    assert deleted == ["b" * 40]
    assert cold == {}


def test_cold_park_expires_after_the_attempt_budget(monkeypatch) -> None:
    deleted: list[str] = []
    monkeypatch.setattr(reaper, "stop_torrent", lambda h: None)
    monkeypatch.setattr(
        reaper, "delete_torrent", lambda h, t, r, **k: deleted.append(h) or True
    )
    cold: dict[str, object] = {
        "c" * 40: {
            "attempts": reaper.COLD_ATTEMPTS - 1,
            "first_cold_at": AT - 10,
            "bytes_done": 100,
        }
    }
    outcome = reaper.cold_park(
        "c" * 40,
        torrent(size=8 * 1024**3, amount_left=4 * 1024**3),
        "swarm-seedless",
        cold,
        AT,
    )
    assert outcome == "deleted"
    assert deleted == ["c" * 40]
    assert "c" * 40 not in cold


def test_retry_cold_restarts_due_entries(monkeypatch) -> None:
    started: list[str] = []
    monkeypatch.setattr(reaper, "start_torrent", lambda h: started.append(h))
    cold: dict[str, object] = {
        "d" * 40: {"state": "cold", "retry_at": AT - 1, "bytes_done": 10}
    }
    records: dict[str, object] = {"d" * 40: {"since": 0}}
    torrents = {"d" * 40: torrent()}
    assert reaper.retry_cold(cold, torrents, records, AT) == 1
    assert started == ["d" * 40]
    assert cold["d" * 40]["state"] == "warm"
    assert "d" * 40 not in records


def test_retry_cold_skips_entries_not_due(monkeypatch) -> None:
    started: list[str] = []
    monkeypatch.setattr(reaper, "start_torrent", lambda h: started.append(h))
    cold: dict[str, object] = {
        "e" * 40: {"state": "cold", "retry_at": AT + 100, "bytes_done": 10}
    }
    assert reaper.retry_cold(cold, {"e" * 40: torrent()}, {}, AT) == 0
    assert started == []


def test_enforce_cold_budget_evicts_oldest(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "COLD_MAX_BYTES", 1000)
    monkeypatch.setattr(reaper, "delete_torrent", lambda h, t, r, **k: True)
    cold: dict[str, object] = {
        "f" * 40: {"bytes_done": 800, "parked_at": AT - 100, "state": "cold"},
        "g" * 40: {"bytes_done": 800, "parked_at": AT - 50, "state": "cold"},
    }
    evicted = reaper.enforce_cold_budget(cold, {}, AT)
    assert evicted == 1
    assert "f" * 40 not in cold
    assert "g" * 40 in cold

def test_queued_torrent_with_metadata_waits_for_its_slot() -> None:
    # size > 0 means metadata arrived; the torrent is merely behind qB's one
    # download slot.  A multi-day restore backlog must not be reaped for that.
    item = torrent(size=1024, state="queuedDL")
    remove, reason = reaper.should_delete(
        item, record(since=AT - 999999, first_seen=AT - 999999), AT
    )
    assert remove is False
    assert reason == "queued-for-slot"

# --- frontier stall -------------------------------------------------------


def test_frontier_stall_parks_when_nobody_holds_the_missing_pieces() -> None:
    item = torrent(state="downloading", progress=0.73, num_seeds=0)
    peers = {"p1": {"progress": 0.735}, "p2": {"progress": 0.70}}
    rec = record(frontier_since=AT - reaper.FRONTIER_SECONDS - 1)
    stalled, reason = reaper.frontier_stalled(item, peers, rec, AT)
    assert stalled is True
    assert reason == "frontier-stalled"


def test_frontier_stall_waits_out_the_grace_window() -> None:
    item = torrent(state="downloading", progress=0.73, num_seeds=0)
    peers = {"p1": {"progress": 0.731}}
    rec = record(frontier_since=AT - 60)
    stalled, reason = reaper.frontier_stalled(item, peers, rec, AT)
    assert stalled is False
    assert reason == "frontier-wait"


def test_frontier_stall_opens_the_window_on_first_sighting() -> None:
    item = torrent(state="downloading", progress=0.73, num_seeds=0)
    peers = {"p1": {"progress": 0.731}}
    rec = record()
    stalled, reason = reaper.frontier_stalled(item, peers, rec, AT)
    assert stalled is False
    assert reason == "frontier-grace"
    assert rec["frontier_since"] == AT


def test_frontier_stall_steps_aside_when_a_peer_is_ahead() -> None:
    item = torrent(state="downloading", progress=0.73, num_seeds=0)
    peers = {"p1": {"progress": 0.80}}
    rec = record(frontier_since=AT - 10000)
    stalled, reason = reaper.frontier_stalled(item, peers, rec, AT)
    assert stalled is False
    assert reason == "peer-ahead"
    assert "frontier_since" not in rec


def test_frontier_stall_ignores_a_connected_seed() -> None:
    item = torrent(state="downloading", progress=0.73, num_seeds=2)
    peers = {"seed": {"progress": 1.0}}
    rec = record(frontier_since=AT - 10000)
    stalled, reason = reaper.frontier_stalled(item, peers, rec, AT)
    assert stalled is False
    assert reason == "peer-ahead"


def test_frontier_stall_skips_inactive_and_near_complete_torrents() -> None:
    peers = {"p1": {"progress": 0.73}}
    rec = record(frontier_since=AT - 10000)
    stalled, reason = reaper.frontier_stalled(
        torrent(state="queuedDL", progress=0.73), peers, rec, AT
    )
    assert stalled is False
    assert reason == "not-active"
    stalled, reason = reaper.frontier_stalled(
        torrent(state="downloading", progress=0.995), peers, rec, AT
    )
    assert stalled is False
    assert reason == "near-complete-kept"


def test_frontier_stall_without_peer_data_keeps_waiting() -> None:
    item = torrent(state="downloading", progress=0.73, num_seeds=0)
    rec = record(frontier_since=AT - 10000)
    stalled, reason = reaper.frontier_stalled(item, None, rec, AT)
    assert stalled is False
    assert reason == "no-peer-data"



def test_rotate_stalled_parks_after_the_window_when_a_queue_waits() -> None:
    tor = torrent(state="downloading", dlspeed=10240, progress=0.5)
    rec = {"rotate_since": AT - reaper.ROTATE_SECONDS - 1}

    rotate, reason = reaper.rotate_stalled(rec, tor, AT, True)

    assert rotate is True
    assert reason == "rotate-slow-10240Bps"


def test_rotate_stalled_waits_out_the_window() -> None:
    tor = torrent(state="downloading", dlspeed=10240, progress=0.5)
    rec = {"rotate_since": AT - 60}

    rotate, reason = reaper.rotate_stalled(rec, tor, AT, True)

    assert rotate is False
    assert reason == "rotate-window"


def test_rotate_stalled_resets_when_the_speed_recovers() -> None:
    tor = torrent(state="downloading", dlspeed=reaper.ROTATE_SPEED_BYTES, progress=0.5)
    rec = {"rotate_since": AT - reaper.ROTATE_SECONDS - 1}

    rotate, reason = reaper.rotate_stalled(rec, tor, AT, True)

    assert rotate is False
    assert reason == "rotate-fast-enough"
    assert "rotate_since" not in rec


def test_rotate_stalled_needs_someone_waiting_for_the_slot() -> None:
    tor = torrent(state="downloading", dlspeed=10240, progress=0.5)
    rec = {"rotate_since": AT - reaper.ROTATE_SECONDS - 1}

    rotate, reason = reaper.rotate_stalled(rec, tor, AT, False)

    assert rotate is False
    assert reason == "rotate-no-queue"


def test_rotate_stalled_spares_a_nearly_finished_torrent() -> None:
    tor = torrent(state="downloading", dlspeed=10240, progress=0.99)
    rec = {"rotate_since": AT - reaper.ROTATE_SECONDS - 1}

    rotate, reason = reaper.rotate_stalled(rec, tor, AT, True)

    assert rotate is False
    assert reason == "rotate-near-complete"


def test_rotate_stalled_ignores_a_queued_torrent() -> None:
    tor = torrent(state="queuedDL", dlspeed=0, progress=0.5)
    rec = {"rotate_since": AT - reaper.ROTATE_SECONDS - 1}

    rotate, reason = reaper.rotate_stalled(rec, tor, AT, True)

    assert rotate is False
    assert reason == "rotate-not-active"


def test_cold_entry_started_by_someone_else_becomes_warm() -> None:
    cold = {
        "a" * 40: {"state": "cold", "attempts": 1},
        "b" * 40: {"state": "cold", "attempts": 1},
        "c" * 40: {"state": "warm", "attempts": 1},
    }
    torrents = {
        "a" * 40: {"hash": "a" * 40, "state": "stalledDL"},
        "b" * 40: {"hash": "b" * 40, "state": "stoppedDL"},
        "c" * 40: {"hash": "c" * 40, "state": "downloading"},
    }

    assert reaper.release_started_cold(cold, torrents) == 1

    # The one that is actually running is no longer "parked on purpose", so the
    # rotation logic sees it again; the stopped one keeps waiting for its retry.
    assert cold["a" * 40]["state"] == "warm"
    assert cold["b" * 40]["state"] == "cold"
    assert cold["c" * 40]["state"] == "warm"

