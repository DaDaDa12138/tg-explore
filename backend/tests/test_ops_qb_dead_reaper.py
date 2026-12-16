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
        "fetch_torrent",
        lambda _hash: {"state": "stoppedDL", "added_on": 0, "size": 8 * 1024**3},
    )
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
    monkeypatch.setattr(
        reaper,
        "fetch_torrent",
        lambda _hash: {"state": "stoppedDL", "added_on": 0, "size": 8 * 1024**3},
    )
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
    left = 4 * 1024**3
    tor = torrent(state="downloading", dlspeed=10240, progress=0.5, amount_left=left)
    rec = {
        "rotate_since": AT - reaper.ROTATE_SECONDS - 1,
        "rotate_left": left + 10240 * reaper.ROTATE_SECONDS,
    }

    rotate, reason = reaper.rotate_stalled(rec, tor, AT, True)

    assert rotate is True
    assert reason.startswith("rotate-slow-")


def test_rotate_stalled_waits_out_the_window() -> None:
    tor = torrent(state="downloading", dlspeed=10240, progress=0.5)
    rec = {"rotate_since": AT - 60}

    rotate, reason = reaper.rotate_stalled(rec, tor, AT, True)

    assert rotate is False
    assert reason == "rotate-window"


def test_rotate_stalled_resets_when_the_speed_recovers() -> None:
    left = 4 * 1024**3
    tor = torrent(
        state="downloading", dlspeed=reaper.ROTATE_SPEED_BYTES, progress=0.5,
        amount_left=left,
    )
    rec = {
        "rotate_since": AT - reaper.ROTATE_SECONDS - 1,
        "rotate_left": left + reaper.ROTATE_SPEED_BYTES * (reaper.ROTATE_SECONDS + 10),
    }

    rotate, reason = reaper.rotate_stalled(rec, tor, AT, True)

    assert rotate is False
    assert reason == "rotate-fast-enough"
    assert rec["rotate_since"] == AT
    assert rec["rotate_left"] == left


def test_due_cold_retry_counts_as_a_waiting_candidate() -> None:
    parked = torrent(hash="b" * 40, state="stoppedDL", amount_left=500)
    cold = {"b" * 40: {"state": "cold", "retry_at": AT - 1}}

    assert reaper.has_waiting_candidate([parked], cold, set(), AT) is True

    cold["b" * 40]["retry_at"] = AT + 1
    assert reaper.has_waiting_candidate([parked], cold, set(), AT) is False


def test_waiting_candidate_ignores_active_and_blocked_torrents() -> None:
    active = torrent(hash="c" * 40, state="downloading")
    blocked = torrent(hash="d" * 40, state="stoppedDL")
    cold = {"d" * 40: {"state": "cold", "retry_at": AT - 1}}

    assert reaper.has_waiting_candidate([active], {}, set(), AT) is False
    assert reaper.has_waiting_candidate([blocked], cold, {"d" * 40}, AT) is False


def test_rotate_stalled_needs_someone_waiting_for_the_slot() -> None:
    tor = torrent(state="downloading", dlspeed=10240, progress=0.5)
    rec = {"rotate_since": AT - reaper.ROTATE_SECONDS - 1}

    rotate, reason = reaper.rotate_stalled(rec, tor, AT, False)

    assert rotate is False
    assert reason == "rotate-no-queue"


def test_rotate_stalled_spares_a_nearly_finished_torrent_that_is_moving() -> None:
    tor = torrent(state="downloading", dlspeed=10240, progress=0.99)
    rec = {"rotate_since": AT - reaper.ROTATE_SECONDS - 1}

    rotate, reason = reaper.rotate_stalled(rec, tor, AT, True)

    assert rotate is False
    assert reason == "rotate-near-complete-active"


def test_rotate_stalled_parks_a_stalled_near_complete_torrent() -> None:
    left = 1024 * 1024
    tor = torrent(
        state="stalledDL", dlspeed=0, progress=0.9997, amount_left=left
    )
    rec = {
        "rotate_since": AT - reaper.ROTATE_SECONDS - 1,
        "rotate_left": left + 1024 * 1024,
        "no_progress_active_seconds": reaper.ROTATE_SECONDS + 1,
    }

    rotate, reason = reaper.rotate_stalled(rec, tor, AT, True)

    assert rotate is True
    assert reason.startswith("rotate-slow-")


def test_rotate_stalled_parks_a_stalled_near_complete_without_a_queue() -> None:
    left = 1024 * 1024
    tor = torrent(
        state="stalledDL", dlspeed=0, progress=0.9997, amount_left=left
    )
    rec = {
        "rotate_since": AT - reaper.ROTATE_SECONDS - 1,
        "rotate_left": left + 1024 * 1024,
        "no_progress_active_seconds": reaper.ROTATE_SECONDS + 1,
    }

    rotate, reason = reaper.rotate_stalled(rec, tor, AT, False)

    assert rotate is True
    assert reason.startswith("rotate-slow-")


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


def test_cold_release_resets_stale_rotation_and_active_evidence() -> None:
    h = "d" * 40
    tor = torrent(
        hash=h,
        state="stalledDL",
        progress=0.87,
        amount_left=736_329_728,
        size=5_649_727_488,
    )
    cold = {h: {"state": "cold", "attempts": 1}}
    records = {
        h: {
            "active_seconds": 11_001.0,
            "active_total_seconds": 12_208.0,
            "no_progress_active_seconds": 10_085.0,
            "last_progress": AT - 8_000,
            "progress_base_left": 737_280_000,
            "rotate_since": AT - 8_000,
            "rotate_left": 736_935_936,
            "speed_since": AT - 100_000,
            "speed_left": 5_647_482_880,
        }
    }

    assert reaper.release_started_cold(cold, {h: tor}, records, AT) == 1
    rec = records[h]
    assert cold[h]["state"] == "warm"
    assert rec["active_seconds"] == 0.0
    assert rec["active_window"] is False
    assert rec["no_progress_active_seconds"] == 0.0
    assert rec["last_progress"] == AT
    assert rec["progress_base_left"] == 736_329_728
    assert "rotate_since" not in rec
    assert "rotate_left" not in rec
    assert rec["speed_since"] == AT
    assert rec["speed_left"] == 736_329_728

    # A fresh admission must not be rotated by the pre-park window.
    rotate, reason = reaper.rotate_stalled(rec, tor, AT + 2, True)
    assert rotate is False
    assert reason == "rotate-window"



# --- iteration-017 conditional eviction policy ---------------------------

def guard(**overrides: object) -> dict[str, object]:
    value: dict[str, object] = {
        "paused": set(),
        "blocked": set(),
        "blocked_since": {},
        "room": 10 * 1024**3,
        "free": 20 * 1024**3,
    }
    value.update(overrides)
    return value


def test_protected_tags_and_user_pause_are_never_evicted() -> None:
    tagged = torrent(tags="suk, keep", state="stoppedDL")
    assert reaper.eviction_reason(tagged, record(), guard(), AT) == (
        False,
        "protected-tag",
    )
    user_paused = torrent(state="stoppedDL", tags="suk")
    assert reaper.eviction_reason(user_paused, record(), guard(), AT) == (
        False,
        "user-paused",
    )
    complete = torrent(progress=1.0, state="stoppedUP")
    assert reaper.eviction_reason(complete, record(), guard(), AT) == (
        False,
        "complete",
    )


def test_metadata_blackhole_requires_a_day_and_three_probes() -> None:
    item = torrent(
        size=0,
        amount_left=0,
        progress=0.0,
        state="metaDL",
        has_metadata=False,
        added_on=AT - 86401,
    )
    assert reaper.eviction_reason(
        item, record(since=AT - 86401, meta_probes=2), guard(), AT
    ) == (False, "metadata-pending")
    assert reaper.eviction_reason(
        item, record(since=AT - 86401, meta_probes=3), guard(), AT
    ) == (True, "metadata-blackhole")


def test_seedless_needs_12h_three_windows_and_one_hour_active() -> None:
    item = torrent(
        num_complete=0,
        num_seeds=0,
        size=8 * 1024**3,
        amount_left=4 * 1024**3,
    )
    young = record(
        since=AT - 43201, last_progress=AT - 43201,
        seedless_windows=2, active_seconds=7200,
    )
    assert reaper.eviction_reason(item, young, guard(), AT) == (
        False,
        "seedless-window",
    )
    ready = record(
        since=AT - 43201, last_progress=AT - 43201,
        seedless_windows=3, active_seconds=7200,
    )
    assert reaper.eviction_reason(item, ready, guard(), AT) == (
        True,
        "seedless-ttl",
    )


def test_no_progress_waits_24h() -> None:
    item = torrent(
        num_complete=4,
        num_seeds=0,
        state="stalledDL",
        size=8 * 1024**3,
        amount_left=4 * 1024**3,
    )
    assert reaper.eviction_reason(
        item,
        record(since=AT - 86399, last_progress=AT - 86399, active_seconds=7200),
        guard(), AT,
    ) == (False, "waiting")
    assert reaper.eviction_reason(
        item,
        record(since=AT - 86401, last_progress=AT - 86401, active_seconds=7200),
        guard(), AT,
    ) == (True, "no-progress-ttl")


def test_slow_rule_requires_24h_and_three_hours_active() -> None:
    item = torrent(
        state="downloading",
        progress=0.2,
        amount_left=2 * 1024**3,
        size=8 * 1024**3,
        num_complete=10,
        num_seeds=1,
        time_active=21600,
    )
    rec = record(
        since=AT - 86401,
        speed_since=AT - 1800,
        speed_left=2 * 1024**3,
        active_seconds=10800,
    )
    assert reaper.eviction_reason(item, rec, guard(), AT)[0] is True
    assert reaper.eviction_reason(item, rec, guard(), AT)[1].startswith("slow-ttl-")


def test_oversize_requires_room_six_hours_and_three_confirmations() -> None:
    item = torrent(
        size=21 * 1024**3,
        amount_left=15 * 1024**3,
        progress=0.01,
        num_complete=4,
    )
    rec = record(since=AT - 21601)
    assert reaper.eviction_reason(
        item, rec, guard(room=10 * 1024**3), AT
    ) == (False, "waiting")
    assert reaper.eviction_reason(
        item, rec, guard(room=10 * 1024**3), AT
    ) == (False, "waiting")
    assert reaper.eviction_reason(
        item, rec, guard(room=10 * 1024**3), AT
    ) == (True, "oversize-permanent")
    assert reaper.eviction_reason(
        item, record(since=AT - 60), guard(room=10 * 1024**3), AT
    ) == (False, "waiting")


def test_temporary_no_room_is_not_treated_as_permanent_oversize() -> None:
    item = torrent(
        size=12 * 1024**3,
        amount_left=11 * 1024**3,
        progress=0.003,
        num_complete=4,
    )
    assert reaper.eviction_reason(
        item, record(since=AT - 21601), guard(room=10 * 1024**3), AT
    ) == (False, "waiting")


def test_capacity_blocked_uses_the_guard_timestamp_for_three_days() -> None:
    item = torrent(
        hash="b" * 40,
        size=12 * 1024**3,
        amount_left=11 * 1024**3,
        progress=0.003,
        num_complete=4,
    )
    g = guard(
        blocked={"b" * 40},
        blocked_since={"b" * 40: AT - 3 * 86400},
        room=10 * 1024**3,
    )
    assert reaper.eviction_reason(
        item, record(since=AT - 60), g, AT
    ) == (True, "capacity-blocked-ttl")
    g = guard(
        blocked={"b" * 40},
        blocked_since={"b" * 40: AT - 60},
        room=10 * 1024**3,
    )
    assert reaper.eviction_reason(
        item, record(since=AT - 60), g, AT
    ) == (False, "capacity-blocked-wait")


def test_near_complete_gets_an_extra_half_day() -> None:
    item = torrent(progress=0.99, amount_left=10 * 1024**2, state="stalledDL")
    assert reaper.eviction_reason(
        item, record(since=AT - 129599, last_progress=AT - 129599), guard(), AT
    ) == (False, "near-complete-kept")
    assert reaper.eviction_reason(
        item, record(since=AT - 129601, last_progress=AT - 129601), guard(), AT
    ) == (True, "near-complete-no-progress")


def test_budget_limits_are_persistent() -> None:
    state: dict[str, object] = {}
    assert reaper.budget_allows(state, AT) is True
    state["budget"] = {"day": "1970-01-12", "count": 10, "bytes": 0}
    assert reaper.budget_allows(state, AT) is False
    state["budget"] = {"day": "1970-01-12", "count": 0, "bytes": 10 * 1024**3}
    assert reaper.budget_allows(state, AT, 1) is False
    state["budget"] = {"day": "1970-01-12", "count": 0, "bytes": 10 * 1024**3 - 1}
    assert reaper.budget_allows(state, AT, 1) is True


def test_cooldown_blocks_a_recently_evicted_hash() -> None:
    item = torrent(state="stalledDL", size=21 * 1024**3, amount_left=15 * 1024**3)
    state = {"cooldowns": {"a" * 40: AT + 60}}
    assert reaper.eviction_reason(
        item, record(since=AT - 21601), guard(room=10 * 1024**3), AT, state
    ) == (False, "cooldown-hold")


def test_archive_cooldown_is_hydrated_without_state_metadata(monkeypatch, tmp_path) -> None:
    archive = tmp_path / "evictions.jsonl"
    archive.write_text(
        '{"action":"evict","ts":"1970-01-12T13:00:00+00:00","hash":"' + "a" * 40 + '"}\n'
        '{"action":"evict","ts":"1969-12-01T00:00:00+00:00","hash":"' + "b" * 40 + '"}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(reaper, "EVICTION_ARCHIVE", archive)
    state: dict[str, object] = {}
    assert reaper.hydrate_archive_cooldowns(state, AT) is True
    assert state["cooldowns"]["a" * 40] > AT
    assert "b" * 40 not in state["cooldowns"]
    assert reaper.hydrate_archive_cooldowns(state, AT) is False


def test_pending_intent_reserves_rolling_budget() -> None:
    state = {
        "budget_events": [],
        "pending_evictions": {
            "op": {"status": "REQUESTED", "bytes": 10 * 1024**3 + 1}
        },
    }
    assert reaper.budget_allows(state, AT) is False


def test_archived_pending_intent_is_reconciled_without_duplicate_delete(monkeypatch) -> None:
    state = {
        "pending_evictions": {
            "op": {"status": "REQUESTED", "hash": "a" * 40, "bytes": 1}
        }
    }
    monkeypatch.setattr(reaper, "archive_has", lambda operation_id: True)
    monkeypatch.setattr(reaper, "save_state", lambda value: None)
    assert reaper.reconcile_pending(state, AT) == 1
    assert state["pending_evictions"] == {}


def test_rolling_budget_counts_only_the_last_24_hours() -> None:
    state: dict[str, object] = {
        "budget_events": [
            {"ts": AT - 90000, "bytes": 10 * 1024**3, "hash": "old"},
            {"ts": AT - 3600, "bytes": 1024, "hash": "new"},
        ]
    }
    assert reaper.budget_allows(state, AT) is True
    assert reaper.budget_allows(state, AT, 10 * 1024**3) is False


def test_budget_counts_downloaded_bytes_not_nominal_size() -> None:
    state: dict[str, object] = {"budget": {"day": "1970-01-12", "count": 0, "bytes": 0}}
    item = torrent(
        size=11_539_560_044,
        amount_left=11_494_225_516,
        downloaded=45_334_528,
    )
    reaper.record_budget(state, item)
    assert state["budget"] == {
        "day": "1970-01-12",
        "count": 1,
        "bytes": 45_334_528,
    }


def test_reconfirm_rejects_a_changed_generation(monkeypatch) -> None:
    item = torrent(tags="suk", category="suk", content_path="/downloads/a")
    monkeypatch.setattr(reaper, "fetch_torrent", lambda h: dict(item))
    assert reaper.reconfirm(item) is True
    monkeypatch.setattr(
        reaper, "fetch_torrent", lambda h: dict(item, added_on=123)
    )
    assert reaper.reconfirm(item) is False


def test_exclusive_path_rejects_a_shared_tree() -> None:
    item = torrent(content_path="/downloads/a")
    other = torrent(hash="b" * 40, content_path="/downloads/a/sub")
    assert reaper.exclusive_path(item, {"a" * 40: item, "b" * 40: other}) is False
    other["content_path"] = "/downloads/b"
    assert reaper.exclusive_path(item, {"a" * 40: item, "b" * 40: other}) is True


def test_exclusive_path_ignores_metadata_only_roots() -> None:
    item = torrent(content_path="/downloads/show/item", save_path="/downloads")
    meta = torrent(
        hash="b" * 40,
        state="metaDL",
        progress=0,
        size=0,
        downloaded=0,
        content_path="/downloads",
        save_path="/downloads",
    )
    assert reaper.exclusive_path(item, {"a" * 40: item, "b" * 40: meta}) is True


def test_exclusive_path_allows_metadata_only_root_over_a_payload() -> None:
    # A metadata-only magnet can report the shared /downloads root as its
    # content_path.  It owns no bytes, so a real payload below that root must
    # not block its own mature metadata failure.
    meta = torrent(
        state="metaDL",
        progress=0,
        size=0,
        downloaded=0,
        content_path="/downloads",
        save_path="/downloads",
    )
    payload = torrent(
        hash="b" * 40,
        state="stoppedDL",
        progress=0.2,
        size=1024,
        downloaded=200,
        content_path="/downloads/show/item",
        save_path="/downloads",
    )
    assert reaper.exclusive_path(meta, {"a" * 40: meta, "b" * 40: payload}) is True
    assert reaper.eviction_delete_files(meta) is False
    assert reaper.eviction_delete_files(payload) is True


def test_exclusive_path_still_rejects_a_real_overlapping_payload() -> None:
    item = torrent(content_path="/downloads/show/item", save_path="/downloads")
    other = torrent(
        hash="b" * 40,
        state="stoppedDL",
        progress=0.2,
        size=1024,
        downloaded=200,
        content_path="/downloads/show",
        save_path="/downloads",
    )
    assert reaper.exclusive_path(item, {"a" * 40: item, "b" * 40: other}) is False


def test_archive_is_private_and_bounded(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(reaper, "EVICTION_ARCHIVE", tmp_path / "evictions.jsonl")
    monkeypatch.setattr(reaper, "DRY_RUN", False)
    monkeypatch.setattr(reaper, "EVICTION_ARCHIVE_MAX_LINES", 2)
    for _ in range(3):
        reaper.archive_eviction(torrent(), "no-progress-72h", True)
    lines = (tmp_path / "evictions.jsonl").read_text().splitlines()
    assert len(lines) == 2
    assert (tmp_path / "evictions.jsonl").stat().st_mode & 0o777 == 0o600


def test_legacy_state_migrates_archive_budget_without_a_candidate(monkeypatch, tmp_path) -> None:
    archive = tmp_path / "evictions.jsonl"
    archive.write_text(
        '{"action":"evict","ts":"1970-01-12T12:46:40+00:00",'
        '"hash":"' + "a" * 40 + '","size":1000,"amount_left":400}\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(reaper, "EVICTION_ARCHIVE", archive)
    state: dict[str, object] = {
        "budget": {"day": "1970-01-12", "count": 1, "bytes": 600},
        "torrents": {},
    }
    assert reaper.migrate_state(state, AT) is True
    assert state["budget_events"] == [
        {
            "ts": AT - 3600,
            "bytes": 600,
            "hash": "a" * 40,
            "operation_id": "archive:" + "a" * 40 + ":" + str(AT - 3600),
        }
    ]
    assert state["pending_evictions"] == {}
    assert reaper.migrate_state(state, AT) is False


def test_legacy_state_without_archive_preserves_same_day_budget(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(reaper, "EVICTION_ARCHIVE", tmp_path / "missing.jsonl")
    state: dict[str, object] = {
        "budget": {"day": "1970-01-12", "count": 1, "bytes": 600},
        "torrents": {},
    }
    assert reaper.migrate_state(state, AT) is True
    assert state["budget_events"][0]["ts"] == AT
    assert state["budget_events"][0]["bytes"] == 600
    assert state["budget_events"][0]["operation_id"] == "legacy-budget"


def test_legacy_state_old_day_budget_is_not_revived(monkeypatch, tmp_path) -> None:
    monkeypatch.setattr(reaper, "EVICTION_ARCHIVE", tmp_path / "missing.jsonl")
    state: dict[str, object] = {
        "budget": {"day": "1970-01-11", "count": 1, "bytes": 600},
        "torrents": {},
    }
    assert reaper.migrate_state(state, AT) is True
    assert state["budget_events"] == []


def test_pressure_shortens_no_progress_but_still_requires_active_time() -> None:
    item = torrent(
        state="stalledDL",
        progress=0.5,
        amount_left=4 * 1024**3,
        size=8 * 1024**3,
        num_complete=4,
        num_seeds=1,
    )
    rec = record(
        since=AT - 43201,
        last_progress=AT - 43201,
        active_seconds=7200,
    )
    assert reaper.eviction_reason(item, rec, guard(), AT) == (False, "waiting")
    assert reaper.eviction_reason(
        item, rec, guard(), AT, pressure=True
    ) == (True, "no-progress-ttl")

    short = record(
        since=AT - 43201,
        last_progress=AT - 43201,
        active_seconds=3600,
    )
    assert reaper.eviction_reason(
        item, short, guard(), AT, pressure=True
    ) == (False, "waiting")


def test_old_torrent_with_recent_progress_is_not_reaped() -> None:
    item = torrent(
        state="stalledDL",
        progress=0.5,
        amount_left=4 * 1024**3,
        size=8 * 1024**3,
        num_complete=4,
        num_seeds=1,
    )
    rec = record(
        since=AT - 7 * 86400,
        first_seen=AT - 7 * 86400,
        last_progress=AT - 60,
        active_seconds=7200,
    )
    assert reaper.eviction_reason(item, rec, guard(), AT) == (False, "waiting")


def test_oversize_confirmations_reset_when_room_recovers() -> None:
    item = torrent(
        size=21 * 1024**3,
        amount_left=15 * 1024**3,
        progress=0.01,
        num_complete=4,
    )
    rec = record(since=AT - 21601)
    tight = guard(room=10 * 1024**3)
    for _ in range(reaper.OVERSIZE_CONFIRMATIONS):
        reaper.eviction_reason(item, rec, tight, AT)
    assert rec["oversize_confirms"] == reaper.OVERSIZE_CONFIRMATIONS
    assert reaper.eviction_reason(
        item, rec, guard(room=100 * 1024**3), AT
    ) == (False, "waiting")
    assert "oversize_confirms" not in rec
    assert reaper.eviction_reason(item, rec, tight, AT) == (False, "waiting")


def test_metadata_pressure_uses_three_hours_and_probes() -> None:
    item = torrent(
        size=0,
        amount_left=0,
        progress=0.0,
        state="metaDL",
        has_metadata=False,
        added_on=AT - 10801,
    )
    rec = record(since=AT - 10801, meta_probes=3)
    assert reaper.eviction_reason(item, rec, guard(), AT) == (
        False,
        "metadata-pending",
    )
    assert reaper.eviction_reason(
        item, rec, guard(), AT, pressure=True
    ) == (True, "metadata-blackhole")


def test_rotation_parks_without_deleting(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "DRY_RUN", True)
    cold: dict[str, object] = {}
    item = torrent(state="downloading", amount_left=4 * 1024**3)
    assert reaper.park_rotation("a" * 40, item, "rotate-slow-0Bps", cold, AT)
    # Dry-run is an observation only: no qB call and no cold-state mutation.
    assert cold == {}


def test_active_window_counts_current_download_time_only() -> None:
    rec: dict[str, object] = {}
    active = torrent(state="downloading")
    reaper.observe_active(rec, active, AT - 3600)
    reaper.observe_active(rec, active, AT)
    assert rec["active_seconds"] == 3600
    reaper.observe_active(rec, torrent(state="stoppedDL"), AT + 60)
    assert rec["active_seconds"] == 0
    assert rec["active_window"] is False


def test_active_total_survives_a_cold_rotation() -> None:
    rec = record()
    reaper.observe_active(rec, torrent(state="downloading"), AT)
    assert rec["active_total_seconds"] == 0.0
    reaper.observe_active(rec, torrent(state="downloading"), AT + 1800)
    assert rec["active_seconds"] == 1800
    reaper.observe_active(rec, torrent(state="stoppedDL"), AT + 1801)
    assert rec["active_seconds"] == 0
    reaper.observe_active(rec, torrent(state="downloading"), AT + 9001)
    assert rec["active_seconds"] == 0
    assert rec["active_total_seconds"] == 1800
    reaper.observe_active(rec, torrent(state="downloading"), AT + 10801)
    assert rec["active_seconds"] == 1800
    assert rec["active_total_seconds"] == 3600


def test_short_rotation_keeps_last_progress_but_long_pause_resets_window() -> None:
    rec = record(last_progress=AT - 20_000, no_progress_active_seconds=1800)
    reaper.reset_stall_clock(rec, torrent(state="stoppedDL"), AT)
    reaper.reset_stall_clock(rec, torrent(state="stalledDL"), AT + 1800)
    assert rec["last_progress"] == AT - 20_000
    assert rec["no_progress_active_seconds"] == 1800
    assert rec["since"] == AT + 1800

    rec = record(last_progress=AT - 20_000, no_progress_active_seconds=1800)
    reaper.reset_stall_clock(rec, torrent(state="stoppedDL"), AT)
    reaper.reset_stall_clock(rec, torrent(state="stalledDL"), AT + 21_601)
    assert rec["no_progress_active_seconds"] == 0


def test_no_progress_matures_across_short_rotations() -> None:
    item = torrent(state="stalledDL", progress=0.4, amount_left=2 * 1024**3, num_complete=4)
    rec = record(
        since=AT - 90_000,
        last_progress=AT - 90_000,
        active_total_seconds=7200,
        no_progress_active_seconds=7200,
    )
    reaper.reset_stall_clock(rec, item, AT)
    assert reaper.eviction_reason(item, rec, guard(), AT) == (
        True,
        "no-progress-ttl",
    )


def test_generation_change_resets_active_evidence() -> None:
    rec = record()
    reaper.observe_active(rec, torrent(state="downloading", added_on=100), AT)
    reaper.observe_active(rec, torrent(state="downloading", added_on=100), AT + 3600)
    assert rec["active_total_seconds"] == 3600
    reaper.observe_active(rec, torrent(state="downloading", added_on=200), AT + 3601)
    assert rec["active_total_seconds"] == 0
    assert rec["active_seconds"] == 0


def test_cumulative_sub_mib_progress_prevents_a_false_no_progress_clock() -> None:
    rec = {
        "amount_left": 10 * 1024 * 1024,
        "progress_base_left": 10 * 1024 * 1024,
        "last_progress": AT,
        "no_progress_active_seconds": 3600.0,
    }
    # Each sample is below one MiB, but together they are real progress.
    assert not reaper.observe_progress(
        rec, torrent(amount_left=10 * 1024 * 1024 - 400 * 1024), AT + 300
    )
    assert not reaper.observe_progress(
        rec, torrent(amount_left=10 * 1024 * 1024 - 800 * 1024), AT + 600
    )
    assert reaper.observe_progress(
        rec, torrent(amount_left=10 * 1024 * 1024 - 1200 * 1024), AT + 900
    )
    assert rec["last_progress"] == AT + 900
    assert rec["no_progress_active_seconds"] == 0.0
    assert rec["progress_base_left"] == 10 * 1024 * 1024 - 1200 * 1024


def test_recheck_or_selected_file_change_restarts_the_progress_baseline() -> None:
    rec = {
        "amount_left": 10 * 1024 * 1024,
        "progress_base_left": 10 * 1024 * 1024,
        "last_progress": AT,
        "no_progress_active_seconds": 7200.0,
    }
    assert reaper.observe_progress(
        rec, torrent(amount_left=12 * 1024 * 1024), AT + 300
    )
    assert rec["progress_base_left"] == 12 * 1024 * 1024
    assert rec["last_progress"] == AT + 300
    assert rec["no_progress_active_seconds"] == 0.0


# --- iteration-031 system-cold ownership --------------------------------

def test_system_cold_requires_same_generation_provenance() -> None:
    item = torrent(state="stoppedDL", added_on=1234, size=1024)
    entry = {
        "state": "cold",
        "source": "reaper-park",
        "stop_confirmed": True,
        "added_on": 1234,
        "size": 1024,
    }
    assert reaper.cold_owned(item, {item["hash"]: entry}) is True

    assert reaper.cold_owned(
        item, {item["hash"]: {**entry, "added_on": 999}}
    ) is False
    assert reaper.cold_owned(
        item, {item["hash"]: {**entry, "size": 2048}}
    ) is False
    assert reaper.cold_owned(
        item, {item["hash"]: {**entry, "stop_confirmed": False}}
    ) is False
    assert reaper.cold_owned(
        item, {item["hash"]: {**entry, "source": None}}
    ) is False


def test_user_paused_is_protected_even_with_a_cold_record() -> None:
    item = torrent(state="pausedDL", added_on=1234, size=1024)
    entry = {
        "state": "cold",
        "source": "reaper-park",
        "stop_confirmed": True,
        "added_on": 1234,
        "size": 1024,
    }
    assert reaper.protected_reason(
        item, guard(), AT, {item["hash"]: entry}
    ) == "user-paused"


def test_system_stopped_cold_is_not_misclassified_as_user_paused(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "INCLUDE_STOPPED", True)
    item = torrent(state="stoppedDL", added_on=1234, size=1024)
    entry = {
        "state": "cold",
        "source": "reaper-park",
        "stop_confirmed": True,
        "added_on": 1234,
        "size": 1024,
    }
    assert reaper.protected_reason(
        item, guard(), AT, {item["hash"]: entry}
    ) is None


def test_legacy_or_unowned_stopped_torrent_stays_user_paused() -> None:
    item = torrent(state="stoppedDL", added_on=1234, size=1024)
    legacy = {
        "state": "cold",
        "source": None,
        "stop_confirmed": None,
        "added_on": None,
        "size": 1024,
    }
    assert reaper.protected_reason(
        item, guard(), AT, {item["hash"]: legacy}
    ) == "user-paused"
    assert reaper.protected_reason(item, guard(), AT, None) == "user-paused"


def test_guard_paused_stopped_torrent_is_still_admitted_for_evaluation(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "INCLUDE_STOPPED", True)
    item = torrent(state="stoppedDL", added_on=1234, size=1024)
    assert reaper.protected_reason(
        item, guard(paused={item["hash"]}), AT, None
    ) is None


def test_rotate_park_records_the_system_cold_generation(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "DRY_RUN", False)
    monkeypatch.setattr(reaper, "stop_torrent", lambda _hash: None)
    monkeypatch.setattr(
        reaper,
        "fetch_torrent",
        lambda _hash: {"state": "stoppedDL", "added_on": 1234, "size": 1024},
    )
    item = torrent(state="downloading", added_on=1234, size=1024, amount_left=500)
    cold: dict[str, object] = {}
    assert reaper.park_rotation(str(item["hash"]), item, "rotate-slow-0Bps", cold, AT) is True
    entry = cold[item["hash"]]
    assert entry["source"] == "reaper-park"
    assert entry["stop_confirmed"] is True
    assert entry["added_on"] == 1234
    assert entry["size"] == 1024


def test_cold_park_does_not_record_a_failed_stop(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "DRY_RUN", False)
    monkeypatch.setattr(
        reaper,
        "stop_torrent",
        lambda _hash: (_ for _ in ()).throw(OSError("qB unavailable")),
    )
    item = torrent(state="downloading", added_on=1234, size=1024, amount_left=500)
    cold: dict[str, object] = {}
    assert reaper.cold_park(str(item["hash"]), item, "slow", cold, AT) == "failed"
    assert item["hash"] not in cold


def test_rotate_park_requires_stopped_readback(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "DRY_RUN", False)
    monkeypatch.setattr(reaper, "stop_torrent", lambda _hash: None)
    monkeypatch.setattr(
        reaper,
        "fetch_torrent",
        lambda _hash: {"state": "downloading", "added_on": 1234, "size": 1024},
    )
    item = torrent(state="downloading", added_on=1234, size=1024, amount_left=500)
    cold: dict[str, object] = {}
    assert reaper.park_rotation(str(item["hash"]), item, "rotate-slow-0Bps", cold, AT) is False
    assert item["hash"] not in cold


def test_cold_park_requires_stopped_readback(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "DRY_RUN", False)
    monkeypatch.setattr(reaper, "stop_torrent", lambda _hash: None)
    monkeypatch.setattr(
        reaper,
        "fetch_torrent",
        lambda _hash: {"state": "downloading", "added_on": 1234, "size": 1024},
    )
    item = torrent(state="downloading", added_on=1234, size=1024, amount_left=500)
    cold: dict[str, object] = {}
    assert reaper.cold_park(str(item["hash"]), item, "slow", cold, AT) == "failed"
    assert item["hash"] not in cold


def test_dry_run_does_not_mutate_cold(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "DRY_RUN", True)
    item = torrent(state="downloading", added_on=1234, size=1024, amount_left=500)
    cold: dict[str, object] = {}
    assert reaper.park_rotation(str(item["hash"]), item, "rotate-slow-0Bps", cold, AT) is True
    assert cold == {}
    assert reaper.cold_park(str(item["hash"]), item, "slow", cold, AT) == "parked"
    assert cold == {}


def test_dry_run_expired_cold_does_not_mutate_state(monkeypatch) -> None:
    monkeypatch.setattr(reaper, "DRY_RUN", True)
    item = torrent(size=8 * 1024**3, amount_left=4 * 1024**3)
    cold: dict[str, object] = {
        "c" * 40: {"attempts": reaper.COLD_ATTEMPTS, "first_cold_at": AT - 10}
    }
    assert reaper.cold_park("c" * 40, item, "expired", cold, AT) == "deleted"
    assert "c" * 40 in cold


# --- FAST_TURNOVER (iteration-038) ---------------------------------------


def fast_item(**overrides: object) -> dict[str, object]:
    value = torrent(
        state="downloading",
        progress=0.5,
        size=8 * 1024**3,
        amount_left=4 * 1024**3,
        tags="suk",
        content_path="/downloads/TEST-001",
        save_path="/downloads",
        added_on=1234,
    )
    value.update(overrides)
    return value


def fast_record() -> dict[str, object]:
    return {}


def test_fast_turnover_needs_effective_time_not_queue_age() -> None:
    item = fast_item()
    rec = fast_record()
    reaper.observe_fast_probe(rec, item, AT)
    assert reaper.fast_eviction_reason(item, rec, guard(), AT) == (
        False,
        "probe-warmup",
    )
    reaper.observe_fast_probe(rec, item, AT + 300)
    assert reaper.fast_eviction_reason(item, rec, guard(), AT + 300) == (
        False,
        "probe-sampling",
    )
    # No byte moved for 20 minutes of real active time.
    for offset in (600, 900, 1200):
        reaper.observe_fast_probe(rec, item, AT + offset)
    assert reaper.fast_eviction_reason(item, rec, guard(), AT + 1200) == (
        True,
        "no-progress-probe",
    )


def test_fast_turnover_does_not_delete_a_queued_task() -> None:
    item = fast_item(state="queuedDL")
    rec = fast_record()
    reaper.observe_fast_probe(rec, item, AT)
    assert reaper.fast_eviction_reason(item, rec, guard(), AT + 86400) == (
        False,
        "waiting-for-slot",
    )


def test_fast_turnover_keeps_a_task_with_real_byte_progress() -> None:
    item = fast_item()
    rec = fast_record()
    for offset in range(0, 1801, 300):
        current = fast_item(amount_left=4 * 1024**3 - offset * 512 * 1024)
        reaper.observe_fast_probe(rec, current, AT + offset)
    assert reaper.fast_eviction_reason(item, rec, guard(), AT + 1800) == (
        False,
        "healthy-probe",
    )


def test_fast_turnover_metadata_timeout_uses_metadata_time() -> None:
    item = fast_item(
        state="metaDL",
        size=0,
        amount_left=0,
        progress=0.0,
        has_metadata=False,
        content_path="",
    )
    rec = fast_record()
    for offset in (0, 300, 600):
        reaper.observe_fast_probe(rec, item, AT + offset)
    assert reaper.fast_eviction_reason(item, rec, guard(), AT + 600) == (
        True,
        "metadata-probe-timeout",
    )


def test_fast_turnover_near_complete_gets_one_extra_window() -> None:
    item = fast_item(
        progress=0.97,
        amount_left=100 * 1024**2,
        content_path="/downloads/TEST-001",
    )
    rec = fast_record()
    for offset in range(0, 1201, 300):
        reaper.observe_fast_probe(rec, item, AT + offset)
    assert reaper.fast_eviction_reason(item, rec, guard(), AT + 1200) == (
        False,
        "near-complete-grace",
    )
    reaper.observe_fast_probe(rec, item, AT + 1500)
    assert reaper.fast_eviction_reason(item, rec, guard(), AT + 1500) == (
        False,
        "near-complete-grace",
    )
    reaper.observe_fast_probe(rec, item, AT + 1800)
    assert reaper.fast_eviction_reason(item, rec, guard(), AT + 1800) == (
        True,
        "near-complete-no-progress",
    )


def test_fast_turnover_slow_windows_are_evidence() -> None:
    item = fast_item(amount_left=8 * 1024**3, size=16 * 1024**3, progress=0.5)
    rec = fast_record()
    left = 8 * 1024**3
    for offset in range(0, 1801, 600):
        current = fast_item(amount_left=left - 1024**2, size=16 * 1024**3)
        reaper.observe_fast_probe(rec, current, AT + offset)
        left -= 1024**2
    assert reaper.fast_eviction_reason(item, rec, guard(), AT + 1800) == (
        True,
        "slow-probe",
    )


def test_fast_turnover_does_not_count_paused_time_in_slow_windows() -> None:
    item = fast_item(amount_left=8 * 1024**3, size=16 * 1024**3, progress=0.5)
    rec = fast_record()
    reaper.observe_fast_probe(rec, item, AT)
    reaper.observe_fast_probe(rec, fast_item(amount_left=8 * 1024**3, size=16 * 1024**3), AT + 600)
    # The task is queued/stopped for a long wall-clock interval, then resumes.
    reaper.observe_fast_probe(rec, fast_item(state="stoppedDL", amount_left=8 * 1024**3, size=16 * 1024**3), AT + 3600)
    reaper.observe_fast_probe(rec, item, AT + 3660)
    # One active window is not enough to carry the pre-pause slow window.
    assert reaper.fast_eviction_reason(item, rec, guard(), AT + 3660)[1] != "slow-probe"
    assert rec["fast_slow_windows"] == 0
    assert rec["fast_probe_last_gain"] >= AT + 3600


def test_fast_turnover_slow_and_eta_need_min_active_window() -> None:
    item = fast_item(amount_left=8 * 1024**3, size=16 * 1024**3, progress=0.5)
    rec = {
        "fast_probe_active_seconds": 934.0,
        "fast_probe_samples": 4,
        "fast_probe_last_gain": AT,
        "fast_probe_started": AT - 934,
        "fast_slow_windows": 2,
        "fast_eta_windows": 2,
    }
    assert reaper.fast_eviction_reason(item, rec, guard(), AT) == (
        False,
        "healthy-probe",
    )
    rec["fast_probe_active_seconds"] = 1200.0
    assert reaper.fast_eviction_reason(item, rec, guard(), AT) == (
        True,
        "slow-probe",
    )


def test_fast_turnover_gap_resets_speed_windows() -> None:
    item = fast_item(amount_left=8 * 1024**3, size=16 * 1024**3, progress=0.5)
    rec = fast_record()
    reaper.observe_fast_probe(rec, item, AT)
    reaper.observe_fast_probe(rec, item, AT + 600)
    reaper.observe_fast_probe(rec, item, AT + 600 + 3600)
    assert rec["fast_slow_windows"] == 0
    assert rec["fast_eta_windows"] == 0
    assert rec["fast_probe_active_seconds"] == 600.0


def test_fast_tombstone_is_history_only() -> None:
    state: dict[str, object] = {}
    item = fast_item()
    reaper.record_fast_tombstone(state, item, AT)
    tombstones = state["tombstones"]
    assert isinstance(tombstones, dict)
    assert str(item["hash"]) in tombstones
    # A manual re-add is represented by a new added_on.  Nothing in the fast
    # gate consults the tombstone, so the new generation can be probed again.
    readded = fast_item(added_on=9999)
    rec = fast_record()
    reaper.observe_fast_probe(rec, readded, AT + 100)
    assert reaper.fast_eviction_reason(readded, rec, guard(), AT + 100) == (
        False,
        "probe-warmup",
    )


def test_fast_circuit_opens_after_three_failed_deletes_and_closes_on_success() -> None:
    state: dict[str, object] = {}
    for offset in (0, 10, 20):
        reaper.note_fast_circuit(state, False, AT + offset)
    assert reaper.fast_circuit_open(state, AT + 30) is True
    reaper.note_fast_circuit(state, True, AT + 40)
    assert reaper.fast_circuit_open(state, AT + 50) is False


def test_fast_turnover_rejects_an_incomplete_swarm() -> None:
    item = fast_item(
        size=16 * 1024**3,
        amount_left=8 * 1024**3,
        progress=0.5,
        availability=0.5,
    )
    rec = fast_record()
    for offset in range(0, 1201, 300):
        current = fast_item(
            size=16 * 1024**3,
            amount_left=8 * 1024**3,
            progress=0.5,
            availability=0.5,
        )
        reaper.observe_fast_probe(rec, current, AT + offset)
    assert reaper.fast_eviction_reason(item, rec, guard(), AT + 1200) == (
        True,
        "swarm-incomplete",
    )


def test_fast_turnover_keeps_a_healthy_partial_swarm() -> None:
    item = fast_item(
        size=16 * 1024**3,
        amount_left=8 * 1024**3,
        progress=0.5,
        availability=0.5,
    )
    rec = fast_record()
    for offset in range(0, 1201, 300):
        current = fast_item(
            size=16 * 1024**3,
            amount_left=8 * 1024**3 - offset * 1024**3 // 300,
            progress=0.5 + offset / 4800,
            availability=0.5,
        )
        reaper.observe_fast_probe(rec, current, AT + offset)
    assert reaper.fast_eviction_reason(item, rec, guard(), AT + 1200) == (
        False,
        "healthy-probe",
    )


def test_fast_turnover_rejects_a_task_with_too_long_eta() -> None:
    item = fast_item(
        size=16 * 1024**3,
        amount_left=8 * 1024**3,
        progress=0.5,
        availability=1.0,
    )
    rec = fast_record()
    for offset in range(0, 1801, 600):
        current = fast_item(
            size=16 * 1024**3,
            amount_left=8 * 1024**3 - offset * 180 * 1024**2 // 600,
            progress=0.5 + offset / 4800,
            availability=1.0,
        )
        reaper.observe_fast_probe(rec, current, AT + offset)
    assert reaper.fast_eviction_reason(item, rec, guard(), AT + 1800) == (
        True,
        "eta-too-long",
    )
