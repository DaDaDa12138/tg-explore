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


def test_no_seed_stalled_is_deleted_after_one_hour() -> None:
    remove, reason = reaper.should_delete(torrent(), record(), AT)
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
    assert reason == "queued"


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
