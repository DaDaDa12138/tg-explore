from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "media_capacity_guard",
    ROOT / "scripts" / "ops" / "media_capacity_guard.py",
)
assert SPEC and SPEC.loader
guard = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(guard)


class FakeQB:
    def __init__(
        self,
        torrents: list[dict[str, Any]],
        *,
        start_state: str = "downloading",
        start_effective: bool = True,
    ) -> None:
        self._torrents = {str(t["hash"]): dict(t) for t in torrents}
        self.start_state = start_state
        self.start_effective = start_effective
        self.started: list[str] = []
        self.stopped: list[str] = []
        self.deleted: list[str] = []

    def torrents(self) -> list[dict[str, Any]]:
        return [dict(t) for t in self._torrents.values()]

    def start(self, hashes: list[str]) -> bool:
        self.started.extend(hashes)
        if self.start_effective:
            for hash_ in hashes:
                self._torrents[hash_]["state"] = self.start_state
        return True

    def stop(self, hashes: list[str]) -> bool:
        self.stopped.extend(hashes)
        for hash_ in hashes:
            self._torrents[hash_]["state"] = "stoppedDL"
        return True

    def delete(self, hashes: list[str], delete_files: bool = True) -> bool:
        self.deleted.extend(hashes)
        for hash_ in hashes:
            self._torrents.pop(hash_, None)
        return True


def test_resume_qb_starts_all_tracked_torrents(
    monkeypatch: Any,
) -> None:
    monkeypatch.setattr(guard.time, "sleep", lambda _seconds: None)
    client = FakeQB(
        [
            {"hash": "a", "state": "stoppedDL"},
            {"hash": "b", "state": "stoppedDL"},
            {"hash": "c", "state": "stoppedDL"},
        ]
    )
    state = {"paused_hashes": ["a", "b", "c"]}

    guard.resume_qb(client, state)

    assert client.started == ["a", "b", "c"]
    assert state["paused_hashes"] == []


def test_resume_qb_skips_blocked_oversize(monkeypatch: Any) -> None:
    monkeypatch.setattr(guard.time, "sleep", lambda _seconds: None)
    client = FakeQB(
        [
            {"hash": "blocked", "state": "stoppedDL"},
            {"hash": "a", "state": "stoppedDL"},
        ]
    )
    state = {"paused_hashes": ["blocked", "a"], "blocked_hashes": ["blocked"]}

    guard.resume_qb(client, state)

    assert client.started == ["a"]
    assert state["paused_hashes"] == []


def test_resume_qb_queues_behind_active_torrent(monkeypatch: Any) -> None:
    monkeypatch.setattr(guard.time, "sleep", lambda _seconds: None)
    client = FakeQB(
        [
            {"hash": "active", "state": "downloading"},
            {"hash": "a", "state": "stoppedDL"},
            {"hash": "b", "state": "stoppedDL"},
        ],
        start_state="queuedDL",
    )
    state = {"paused_hashes": ["a", "b"]}

    guard.resume_qb(client, state)

    assert client.started == ["a", "b"]
    assert client.torrents()[1]["state"] == "queuedDL"
    assert state["paused_hashes"] == []


def test_resume_qb_keeps_hash_when_qb_still_stopped(monkeypatch: Any) -> None:
    monkeypatch.setattr(guard.time, "sleep", lambda _seconds: None)
    client = FakeQB(
        [{"hash": "a", "state": "stoppedDL"}],
        start_effective=False,
    )
    state = {"paused_hashes": ["a"]}

    guard.resume_qb(client, state)

    assert client.started == ["a"]
    assert state["paused_hashes"] == ["a"]


def test_enforce_limits_blocks_oversize_but_not_extra_active() -> None:
    client = FakeQB(
        [
            {"hash": "a", "state": "downloading", "size": 1},
            {"hash": "b", "state": "downloading", "size": guard.MAX_SINGLE_BYTES - 1},
        ]
    )
    state: dict[str, Any] = {}

    guard.enforce_limits(client, client.torrents(), state, free=0)

    assert client.stopped == ["b"]
    # Blocks are timestamped now so they can expire.
    assert list(state["blocked_hashes"]) == ["b"]
    assert state["blocked_hashes"]["b"] > 0


def test_enforce_limits_restops_blocked_torrent_that_got_restarted() -> None:
    client = FakeQB(
        [
            {"hash": "b", "state": "queuedDL", "size": guard.MAX_SINGLE_BYTES - 1},
        ]
    )
    stamp = guard.time.time() - 60
    state: dict[str, Any] = {"blocked_hashes": {"b": stamp}}

    guard.enforce_limits(client, client.torrents(), state, free=0)

    # The cap must survive an external "start" of an already blocked hash.
    assert client.stopped == ["b"]
    assert state["blocked_hashes"]["b"] == stamp


def test_enforce_limits_leaves_blocked_torrent_alone_when_stopped() -> None:
    client = FakeQB(
        [
            {"hash": "b", "state": "stoppedDL", "size": guard.MAX_SINGLE_BYTES - 1},
        ]
    )
    stamp = guard.time.time() - 60
    state: dict[str, Any] = {"blocked_hashes": {"b": stamp}}

    guard.enforce_limits(client, client.torrents(), state, free=0)

    assert client.stopped == []
    assert state["blocked_hashes"]["b"] == stamp
def test_enforce_limits_drops_hashes_of_removed_torrents() -> None:
    client = FakeQB([{"hash": "a", "state": "downloading", "size": 1}])
    stamp = guard.time.time() - 60
    state: dict[str, Any] = {"blocked_hashes": {"gone": stamp}}

    guard.enforce_limits(client, client.torrents(), state, free=0)

    assert state["blocked_hashes"] == {}


def test_enforce_limits_admits_oversize_when_room_allows() -> None:
    left = guard.MAX_SINGLE_BYTES - 1
    client = FakeQB(
        [{"hash": "b", "state": "stoppedDL", "size": left, "amount_left": left}]
    )
    stamp = guard.time.time() - 60
    state: dict[str, Any] = {
        "blocked_hashes": {"b": stamp},
        "paused_hashes": ["b"],
    }
    free = guard.RESERVE_BYTES + left + guard.RESUME_HEADROOM_BYTES

    guard.enforce_limits(client, client.torrents(), state, free)

    # Admission only lifts the block. plan_admission owns the active slot and
    # starts it on the next pass; starting here made it active for one cycle
    # and then parked it again.
    assert client.started == []
    assert client.stopped == []
    assert state["blocked_hashes"] == {}


def test_enforce_limits_does_not_resume_a_user_paused_oversize() -> None:
    left = guard.MAX_SINGLE_BYTES - 1
    client = FakeQB(
        [{"hash": "b", "state": "stoppedDL", "size": left, "amount_left": left}]
    )
    stamp = guard.time.time() - 60
    state: dict[str, Any] = {"blocked_hashes": {"b": stamp}}
    free = guard.RESERVE_BYTES + left + guard.RESUME_HEADROOM_BYTES

    guard.enforce_limits(client, client.torrents(), state, free)

    assert client.started == []
    assert state["blocked_hashes"] == {}


def test_enforce_limits_keeps_block_without_headroom() -> None:
    left = guard.MAX_SINGLE_BYTES - 1
    client = FakeQB(
        [{"hash": "b", "state": "stoppedDL", "size": left, "amount_left": left}]
    )
    stamp = guard.time.time() - 60
    state: dict[str, Any] = {"blocked_hashes": {"b": stamp}}
    free = guard.RESERVE_BYTES + left + 1

    guard.enforce_limits(client, client.torrents(), state, free)

    assert client.started == []
    assert state["blocked_hashes"]["b"] == stamp


def test_enforce_limits_stops_oversize_that_no_longer_fits() -> None:
    left = guard.MAX_SINGLE_BYTES - 1
    client = FakeQB(
        [{"hash": "b", "state": "downloading", "size": left, "amount_left": left}]
    )
    state: dict[str, Any] = {}

    guard.enforce_limits(client, client.torrents(), state, free=1)

    assert client.stopped == ["b"]
    assert "b" in state["blocked_hashes"]


def test_enforce_limits_leaves_running_oversize_that_still_fits() -> None:
    left = guard.MAX_SINGLE_BYTES - 1
    client = FakeQB(
        [{"hash": "b", "state": "downloading", "size": left, "amount_left": left}]
    )
    state: dict[str, Any] = {}

    guard.enforce_limits(client, client.torrents(), state, guard.RESERVE_BYTES + left)

    assert client.stopped == []
    assert state.get("blocked_hashes", {}) == {}


def test_enforce_limits_gates_a_torrent_just_above_the_gate() -> None:
    left = guard.GATE_ABOVE_BYTES + 1
    client = FakeQB(
        [{"hash": "b", "state": "downloading", "size": left, "amount_left": left}]
    )
    state: dict[str, Any] = {}

    guard.enforce_limits(client, client.torrents(), state, free=1)

    # Below the ceiling, but the disk cannot hold it: still stopped.
    assert client.stopped == ["b"]
    assert "b" in state["blocked_hashes"]


def test_enforce_limits_leaves_torrent_at_the_gate_alone() -> None:
    size = guard.GATE_ABOVE_BYTES
    client = FakeQB(
        [{"hash": "b", "state": "downloading", "size": size, "amount_left": size}]
    )
    state: dict[str, Any] = {}

    guard.enforce_limits(client, client.torrents(), state, free=1)

    assert client.stopped == []
    assert state.get("blocked_hashes", {}) == {}


def test_enforce_limits_never_starts_torrent_above_the_ceiling(
    monkeypatch: Any,
) -> None:
    alerts: list[str] = []
    monkeypatch.setattr(guard, "alert", lambda key, text: alerts.append(key))
    size = guard.MAX_SINGLE_BYTES + 1
    client = FakeQB(
        [{"hash": "b", "state": "queuedDL", "size": size, "amount_left": size}]
    )
    state: dict[str, Any] = {}

    # Free space far beyond what the torrent needs must not unlock it.
    guard.enforce_limits(
        client,
        client.torrents(),
        state,
        free=guard.RESERVE_BYTES + size + 10 * guard.GiB,
    )

    assert client.started == []
    assert client.stopped == ["b"]
    assert "b" in state["blocked_hashes"]
    assert alerts and alerts[0].startswith("oversize-hard:")


def test_enforce_limits_blocks_ceiling_torrent_without_repeating_alert(
    monkeypatch: Any,
) -> None:
    alerts: list[str] = []
    monkeypatch.setattr(guard, "alert", lambda key, text: alerts.append(key))
    size = guard.MAX_SINGLE_BYTES + 1
    client = FakeQB(
        [{"hash": "b", "state": "stoppedDL", "size": size, "amount_left": size}]
    )
    state: dict[str, Any] = {"blocked_hashes": {"b": guard.time.time() - 60}}

    guard.enforce_limits(client, client.torrents(), state, free=0)

    assert client.stopped == []
    assert alerts == []


def test_oversize_slack_ignores_bytes_already_on_disk() -> None:
    torrent = {"size": 10 * guard.GiB, "progress": 0.5, "amount_left": 5 * guard.GiB}

    assert guard.oversize_slack(guard.RESERVE_BYTES + 6 * guard.GiB, torrent) == guard.GiB


def test_amount_left_prefers_the_reported_field() -> None:
    assert guard.amount_left({"amount_left": 4096, "size": 1 << 30, "progress": 0.0}) == 4096


def test_amount_left_falls_back_to_size_and_progress() -> None:
    torrent = {"size": 1000, "progress": 0.25}
    assert guard.amount_left(torrent) == 750
    assert guard.amount_left({"size": 1000, "progress": 1.0}) == 0


def test_plan_admission_keeps_a_running_torrent_that_fits() -> None:
    torrents = [{"hash": "a", "state": "downloading", "amount_left": 100}]
    plan = guard.plan_admission(torrents, guard.RESERVE_BYTES + 200)
    assert plan.start == ["a"]
    assert plan.stop == []
    assert plan.need == 100


def test_plan_admission_finishes_the_cheapest_stopped_torrent_first() -> None:
    torrents = [
        {"hash": "big", "state": "stoppedDL", "amount_left": 9 * guard.GiB},
        {"hash": "small", "state": "stoppedDL", "amount_left": guard.GiB},
        {"hash": "mid", "state": "stoppedDL", "amount_left": 3 * guard.GiB},
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 2 * guard.GiB,
    )
    # Only the file that can be finished and uploaded soonest gets the slot.
    assert plan.start == ["small"]
    assert plan.need == guard.GiB


def test_plan_admission_never_reserves_more_than_the_room() -> None:
    # 2026-12-09: one 19 GiB torrent pinned need above any reachable room, so a
    # 27 GiB pile of partials froze every download for eight hours.
    torrents = [{"hash": "huge", "state": "stoppedDL", "amount_left": 19 * guard.GiB}]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 4 * guard.GiB,
    )
    assert plan.start == []
    assert plan.need == 0


def test_plan_admission_parks_a_running_torrent_that_no_longer_fits() -> None:
    torrents = [{"hash": "a", "state": "downloading", "amount_left": 9 * guard.GiB}]
    plan = guard.plan_admission(torrents, guard.RESERVE_BYTES + 2 * guard.GiB)
    assert plan.start == []
    assert plan.stop == ["a"]


def test_plan_admission_parks_queued_torrents_that_cannot_finish() -> None:
    torrents = [
        {"hash": "a", "state": "queuedDL", "amount_left": 9 * guard.GiB},
        {"hash": "b", "state": "queuedDL", "amount_left": guard.GiB},
    ]
    plan = guard.plan_admission(torrents, guard.RESERVE_BYTES + 2 * guard.GiB)
    # qB would promote 'a' the moment the slot frees; 'b' still fits.
    assert plan.stop == ["a"]


def test_plan_admission_honours_the_slot_count() -> None:
    torrents = [
        {"hash": "a", "state": "stoppedDL", "amount_left": 100},
        {"hash": "b", "state": "stoppedDL", "amount_left": 100},
        {"hash": "c", "state": "stoppedDL", "amount_left": 100},
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 1000,
        slots=2,
    )
    assert plan.start == ["a", "b"]
    assert plan.need == 200


def test_plan_admission_only_admits_finishable_torrents_when_staged_is_over() -> None:
    torrents = [
        {"hash": "big", "state": "stoppedDL", "amount_left": 3 * guard.GiB},
        {"hash": "done", "state": "stoppedDL", "amount_left": 100},
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 5 * guard.GiB,
        staged_over=True,
    )
    assert plan.start == ["done"]


def test_plan_admission_resumes_an_admitted_torrent_over_soft_gate() -> None:
    torrents = [
        {"hash": "admitted", "state": "stoppedDL", "amount_left": 2 * guard.GiB},
        {"hash": "other", "state": "stoppedDL", "amount_left": 3 * guard.GiB // 2},
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 5 * guard.GiB,
        staged_over=True,
        resume={"admitted"},
    )
    assert plan.start == ["admitted"]


def test_plan_admission_resumes_an_admitted_torrent_without_guard_ownership() -> None:
    torrents = [
        {"hash": "admitted", "state": "stoppedDL", "amount_left": 100}
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + guard.GiB,
        owned=set(),
        resume={"admitted"},
    )
    assert plan.start == ["admitted"]


def test_plan_admission_does_not_resume_beyond_the_room() -> None:
    torrents = [
        {"hash": "admitted", "state": "stoppedDL", "amount_left": 5 * guard.GiB}
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 2 * guard.GiB,
        staged_over=True,
        resume={"admitted"},
    )
    assert plan.start == []
    assert plan.need == 0


def test_plan_admission_does_not_bypass_soft_gate_without_admission() -> None:
    torrents = [
        {"hash": "big", "state": "stoppedDL", "amount_left": 2 * guard.GiB},
        {"hash": "other", "state": "stoppedDL", "amount_left": 3 * guard.GiB // 2},
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 5 * guard.GiB,
        staged_over=True,
    )
    assert plan.start == []


def test_plan_admission_skips_blocked_hashes() -> None:
    torrents = [{"hash": "a", "state": "stoppedDL", "amount_left": 100}]
    plan = guard.plan_admission(torrents, guard.RESERVE_BYTES + 1000, frozenset(), {"a"})
    assert plan.start == []
    assert plan.need == 0


def test_plan_admission_does_not_start_a_cold_torrent_before_due() -> None:
    # A cold entry that is not due remains parked; only the guard may later
    # promote it once its retry time arrives.
    torrents = [
        {"hash": "cold", "state": "stoppedDL", "amount_left": 100},
        {"hash": "warm", "state": "stoppedDL", "amount_left": 900},
    ]
    plan = guard.plan_admission(
        torrents, guard.RESERVE_BYTES + 2 * guard.GiB, {"cold"}
    )
    assert plan.start == ["warm"]


def test_plan_admission_starts_a_due_cold_torrent() -> None:
    torrents = [
        {"hash": "cold", "state": "stoppedDL", "amount_left": 100},
        {"hash": "warm", "state": "stoppedDL", "amount_left": 900 * 1024**2},
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 2 * guard.GiB,
        {"cold"},
        cold_due={"cold"},
    )
    assert plan.start == ["cold"]


def test_plan_admission_cold_due_still_fits_the_soft_gate() -> None:
    torrents = [
        {"hash": "cold", "state": "stoppedDL", "amount_left": 2 * guard.GiB},
        {"hash": "small", "state": "stoppedDL", "amount_left": 100},
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 3 * guard.GiB,
        {"cold"},
        cold_due={"cold"},
        staged_over=True,
    )
    # The due cold entry is still too large for the soft gate; the small
    # ordinary candidate wins.
    assert plan.start == ["small"]


def test_plan_admission_cold_due_near_finish_passes_soft_gate() -> None:
    torrents = [
        {"hash": "cold", "state": "stoppedDL", "amount_left": 736 * 1024**2}
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 3 * guard.GiB,
        {"cold"},
        cold_due={"cold"},
        staged_over=True,
    )
    assert plan.start == ["cold"]


def test_plan_admission_cold_due_does_not_override_the_active_slot() -> None:
    torrents = [
        {"hash": "active", "state": "downloading", "amount_left": 100},
        {"hash": "cold", "state": "stoppedDL", "amount_left": 100},
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 2 * guard.GiB,
        {"cold"},
        cold_due={"cold"},
        slots=1,
    )
    assert plan.start == ["active"]


def test_cold_due_hashes_reads_only_due_cold_entries(tmp_path: Path) -> None:
    path = tmp_path / "cold.json"
    path.write_text(
        json.dumps(
            {
                "due": {"state": "cold", "retry_at": 100},
                "early": {"state": "cold", "retry_at": 200},
                "warm": {"state": "warm", "retry_at": 100},
                "missing": {"state": "cold"},
            }
        ),
        encoding="utf-8",
    )
    assert guard.cold_due_hashes(path, now=150) == {"due"}


def test_plan_admission_picks_up_a_torrent_qb_stopped_on_its_own() -> None:
    # qB demotes a torrent to stoppedDL when it promotes another; those are
    # candidates too, or the pipeline sits idle with nothing downloading.
    torrents = [{"hash": "demoted", "state": "stoppedDL", "amount_left": 100}]
    plan = guard.plan_admission(torrents, guard.RESERVE_BYTES + 1000)
    assert plan.start == ["demoted"]


def test_resume_hashes_records_admitted_generation(monkeypatch: Any) -> None:
    monkeypatch.setattr(guard.time, "sleep", lambda _: None)

    class Client:
        def start(self, hashes: list[str]) -> bool:
            return True

        def torrents(self) -> list[dict[str, object]]:
            return [{"hash": "a", "state": "downloading", "amount_left": 123}]

    state: dict[str, Any] = {"paused_hashes": ["a"]}
    guard.resume_hashes(Client(), state, ["a"])
    assert state["admitted_hashes"]["a"]["left"] == 123
    assert state["paused_hashes"] == []


def test_alert_timestamps_live_outside_state(tmp_path, monkeypatch: Any) -> None:
    alerts = tmp_path / "alerts.json"
    state = tmp_path / "state.json"
    monkeypatch.setattr(guard, "ALERTS_PATH", alerts)
    monkeypatch.setattr(guard, "STATE_PATH", state)
    monkeypatch.setattr(guard, "ALERT_LOG", tmp_path / "alerts.log")
    monkeypatch.setattr(guard, "ALERT_INTERVAL", 1800)
    monkeypatch.setattr(guard, "run_command", lambda args: (0, ""))
    monkeypatch.setattr(guard.time, "time", lambda: 1_000_000)

    guard.alert("capacity-recovered", "first")
    guard.alert("capacity-recovered", "second")

    stored = guard.read_json(alerts, {})
    assert stored == {"capacity-recovered": 1_000_000}
    # The dedupe state no longer depends on the run_once snapshot of state.json.
    assert not state.exists()
    assert len((tmp_path / "alerts.log").read_text().splitlines()) == 1


def test_alert_migrates_legacy_state_timestamps(tmp_path, monkeypatch: Any) -> None:
    alerts = tmp_path / "alerts.json"
    state = tmp_path / "state.json"
    guard.write_json(state, {"alerts": {"capacity-critical": 999_000}})
    monkeypatch.setattr(guard, "ALERTS_PATH", alerts)
    monkeypatch.setattr(guard, "STATE_PATH", state)
    monkeypatch.setattr(guard, "ALERT_LOG", tmp_path / "alerts.log")
    monkeypatch.setattr(guard, "ALERT_INTERVAL", 1800)
    monkeypatch.setattr(guard, "run_command", lambda args: (0, ""))
    monkeypatch.setattr(guard.time, "time", lambda: 1_000_000)

    guard.alert("capacity-critical", "should be deduped")

    assert not alerts.exists()
    assert not (tmp_path / "alerts.log").exists()


def test_blocked_hashes_prunes_expired_entries(monkeypatch: Any) -> None:
    monkeypatch.setattr(guard, "BLOCK_TTL_SECONDS", 7 * 86400)
    now = 10_000_000.0
    state = {
        "blocked_hashes": {
            "fresh": now - 86400,
            "stale": now - 8 * 86400,
        }
    }
    blocked = guard.blocked_hashes(state, now)
    assert blocked == {"fresh": now - 86400}
    assert state["blocked_hashes"] == {"fresh": now - 86400}


def test_blocked_hashes_migrates_legacy_list(monkeypatch: Any) -> None:
    monkeypatch.setattr(guard, "BLOCK_TTL_SECONDS", 7 * 86400)
    now = 10_000_000.0
    state = {"blocked_hashes": ["abc", "def"]}
    blocked = guard.blocked_hashes(state, now)
    # Legacy entries get a timestamp now instead of blocking forever.
    assert blocked == {"abc": now, "def": now}
    assert guard.blocked_hashes(state, now + 86400) == {"abc": now, "def": now}
    assert guard.blocked_hashes(state, now + 8 * 86400) == {}


def test_clear_stale_amane_flag() -> None:
    state = {"amane_paused": True}
    assert guard.clear_stale_amane_flag(state, "running") is True
    assert state["amane_paused"] is False

    state = {"amane_paused": True}
    assert guard.clear_stale_amane_flag(state, "paused") is False
    assert state["amane_paused"] is True

    state: dict[str, Any] = {}
    assert guard.clear_stale_amane_flag(state, "running") is False

def test_start_pipeline_drops_markers_for_running_units(monkeypatch: Any) -> None:
    active = {"already.service"}
    started: list[str] = []

    monkeypatch.setattr(guard, "service_active", lambda unit: unit in active)

    def fake_action(action: str, unit: str) -> bool:
        started.append(unit)
        active.add(unit)
        return True

    monkeypatch.setattr(guard, "systemd_action", fake_action)
    state: dict[str, Any] = {
        "stopped_services": ["already.service", "down.service"]
    }

    assert guard.start_pipeline(state) == ["down.service"]
    # The unit that was already running must not keep the pipeline marked as
    # stopped, otherwise the partial-recovery branch fires on every pass.
    assert state["stopped_services"] == []
    assert started == ["down.service"]


def test_oversize_torrent_blocked_past_the_ttl_is_never_deleted() -> None:
    size = guard.MAX_SINGLE_BYTES - 1
    client = FakeQB(
        [{"hash": "b", "state": "stoppedDL", "size": size, "amount_left": size}]
    )
    stamp = guard.time.time() - 86400
    state: dict[str, Any] = {"blocked_hashes": {"b": stamp}}

    guard.enforce_limits(client, client.torrents(), state, free=guard.RESERVE_BYTES)

    # Capacity pressure must never delete user-owned data. The block stays and
    # a later pass can admit it when the disk has room.
    assert client.deleted == []
    assert client.stopped == []
    assert state["blocked_hashes"] == {"b": stamp}


def test_oversize_torrent_that_fits_again_is_admitted_not_deleted() -> None:
    left = guard.MAX_SINGLE_BYTES - 1
    client = FakeQB(
        [{"hash": "b", "state": "stoppedDL", "size": left, "amount_left": left}]
    )
    stamp = guard.time.time() - 86400
    state: dict[str, Any] = {"blocked_hashes": {"b": stamp}}
    free = guard.RESERVE_BYTES + left + guard.RESUME_HEADROOM_BYTES

    guard.enforce_limits(client, client.torrents(), state, free)

    assert client.deleted == []
    assert client.started == []
    assert state["blocked_hashes"] == {}



def test_plan_admission_starts_the_oldest_waiting_torrent_when_room_fits() -> None:
    # A stream of small files must not starve a large torrent forever. The
    # oldest queue timestamp wins once the single slot is free.
    torrents = [
        {"hash": "large", "state": "stoppedDL", "amount_left": 19 * guard.GiB},
        {"hash": "small", "state": "stoppedDL", "amount_left": guard.GiB},
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 25 * guard.GiB,
        owned={"large", "small"},
        queue_since={"large": 100.0, "small": 200.0},
    )
    assert plan.start == ["large"]
    assert plan.need == 19 * guard.GiB


def test_plan_admission_does_not_resume_a_user_paused_torrent() -> None:
    torrents = [
        {"hash": "user", "state": "stoppedDL", "amount_left": 100},
        {"hash": "queued", "state": "queuedDL", "amount_left": 100},
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 1000,
        owned=set(),
        queue_since={"user": 1.0, "queued": 2.0},
    )
    assert plan.start == ["queued"]


def test_plan_admission_keeps_an_active_slot_and_waits_for_the_next() -> None:
    torrents = [
        {"hash": "active", "state": "downloading", "amount_left": guard.GiB},
        {"hash": "large", "state": "stoppedDL", "amount_left": 19 * guard.GiB},
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 25 * guard.GiB,
        owned={"large"},
        queue_since={"large": 1.0},
        slots=1,
    )
    assert plan.start == ["active"]
    assert "large" not in plan.start
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 25 * guard.GiB,
        owned={"large"},
        queue_since={"large": 1.0},
        slots=2,
    )
    assert plan.start == ["active", "large"]


def test_an_old_state_without_queue_metadata_is_accepted() -> None:
    state = {"paused_hashes": ["large"], "blocked_hashes": []}
    torrents = [
        {"hash": "large", "state": "stoppedDL", "amount_left": 20 * 1024**3},
        {"hash": "small", "state": "stoppedDL", "amount_left": 1 * 1024**3},
    ]
    plan = guard.plan_admission(
        torrents,
        free=40 * 1024**3,
        owned=set(state["paused_hashes"]),
        queue_since={"large": 1.0, "small": 2.0},
        slots=1,
    )
    assert plan.start == ["large"]
    assert guard.blocked_hashes(state) == {}


def test_plan_admission_prefers_a_new_seed_over_an_old_wait(monkeypatch: Any) -> None:
    now = 1_000_000.0
    monkeypatch.setattr(guard.time, "time", lambda: now)
    torrents = [
        {
            "hash": "old",
            "state": "stoppedDL",
            "amount_left": guard.GiB,
            "added_on": now - 10 * 86400,
            "has_metadata": True,
            "num_complete": 5,
        },
        {
            "hash": "new",
            "state": "stoppedDL",
            "amount_left": guard.GiB,
            "added_on": now - 3600,
            "has_metadata": True,
            "num_complete": 5,
        },
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 2 * guard.GiB,
        queue_since={"old": now - 2 * 86400, "new": now - 3600},
        admit_seq=0,
    )
    assert plan.start == ["new"]


def test_plan_admission_reserves_every_fourth_slot_for_an_old_wait(
    monkeypatch: Any,
) -> None:
    now = 1_000_000.0
    monkeypatch.setattr(guard.time, "time", lambda: now)
    torrents = [
        {
            "hash": "old",
            "state": "stoppedDL",
            "amount_left": guard.GiB,
            "added_on": now - 10 * 86400,
            "has_metadata": True,
            "num_complete": 5,
        },
        {
            "hash": "new",
            "state": "stoppedDL",
            "amount_left": guard.GiB,
            "added_on": now - 3600,
            "has_metadata": True,
            "num_complete": 5,
        },
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 2 * guard.GiB,
        queue_since={"old": now - 2 * 86400, "new": now - 3600},
        admit_seq=3,
    )
    assert plan.start == ["old"]


def test_plan_admission_always_finishes_near_complete_first(
    monkeypatch: Any,
) -> None:
    now = 1_000_000.0
    monkeypatch.setattr(guard.time, "time", lambda: now)
    torrents = [
        {
            "hash": "near",
            "state": "stoppedDL",
            "amount_left": 128 * 1024**2,
            "progress": 0.99,
            "added_on": now - 10 * 86400,
            "has_metadata": True,
            "num_complete": 5,
        },
        {
            "hash": "new",
            "state": "stoppedDL",
            "amount_left": guard.GiB,
            "added_on": now - 3600,
            "has_metadata": True,
            "num_complete": 5,
        },
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 2 * guard.GiB,
        queue_since={"near": now - 10 * 86400, "new": now - 3600},
        admit_seq=3,
    )
    assert plan.start == ["near"]


def test_plan_admission_prefers_high_progress_over_low_availability_new_seed(
    monkeypatch: Any,
) -> None:
    now = 1_000_000.0
    monkeypatch.setattr(guard.time, "time", lambda: now)
    torrents = [
        {
            "hash": "near",
            "state": "stoppedDL",
            "amount_left": 621_756_416,
            "progress": 0.893736,
            "added_on": now - 10 * 86400,
            "has_metadata": True,
            "num_complete": 4,
            "availability": 0.889,
        },
        {
            "hash": "new",
            "state": "stoppedDL",
            "amount_left": 7_833_976_832,
            "progress": 0.0004,
            "added_on": now - 3600,
            "has_metadata": True,
            "num_complete": 4,
            "availability": 0.005,
        },
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 10 * guard.GiB,
        cold_due={"near"},
        queue_since={"near": now - 2 * 86400, "new": now - 3600},
        admit_seq=0,
    )
    assert plan.start == ["near"]


def test_admission_gate_pauses_at_warning_and_resumes_at_health(
    monkeypatch: Any,
) -> None:
    monkeypatch.setattr(guard, "PAUSE_BYTES", 10)
    monkeypatch.setattr(guard, "RESUME_BYTES", 20)
    assert guard.admission_gate(9, {}) == "pause"
    assert guard.admission_gate(15, {"qb_paused": True}) == "wait"
    assert guard.admission_gate(15, {}) == "admit"
    assert guard.admission_gate(20, {"qb_paused": True}) == "admit"


def test_prune_queue_since_drops_removed_hashes() -> None:
    assert guard.prune_queue_since(
        {"kept": 10.0, "handed-off": 20.0}, {"kept", "new"}
    ) == {"kept": 10.0}


def test_admission_matches_rejects_a_new_generation() -> None:
    current = {"hash": "a", "size": 100, "added_on": 20}
    assert guard.admission_matches(current, {"size": 100, "added_on": 20})
    assert not guard.admission_matches(current, {"size": 100, "added_on": 10})
    assert not guard.admission_matches(current, {"size": 99, "added_on": 20})
    assert not guard.admission_matches(current, {})
    # Legacy records with only {at,left} cannot prove generation identity.
    assert not guard.admission_matches(current, {"at": 1, "left": 0})


def test_resume_hashes_does_not_record_an_unconfirmed_start(
    monkeypatch: Any,
) -> None:
    monkeypatch.setattr(guard.time, "sleep", lambda _: None)
    client = FakeQB(
        [{"hash": "a", "state": "stoppedDL"}],
        start_state="stoppedDL",
        start_effective=True,
    )
    state: dict[str, Any] = {"paused_hashes": ["a"]}

    confirmed = guard.resume_hashes(client, state, ["a"])

    assert confirmed == []
    assert "a" not in state.get("admitted_hashes", {})
    assert state["paused_hashes"] == ["a"]
    assert state["admission_pending"]["a"]["attempts"] == 1


def test_resume_hashes_confirms_queued_state(monkeypatch: Any) -> None:
    monkeypatch.setattr(guard.time, "sleep", lambda _: None)
    client = FakeQB([{"hash": "a", "state": "stoppedDL"}], start_state="queuedDL")
    state: dict[str, Any] = {"paused_hashes": ["a"]}

    confirmed = guard.resume_hashes(client, state, ["a"])

    assert confirmed == ["a"]
    assert state["paused_hashes"] == []
    assert state["admitted_hashes"]["a"]["added_on"] == 0
    assert "a" not in state["admission_pending"]


def test_resume_hashes_confirms_after_a_bounded_delay(monkeypatch: Any) -> None:
    monkeypatch.setattr(guard.time, "sleep", lambda _: None)

    class Delayed:
        def __init__(self) -> None:
            self.calls = 0

        def start(self, hashes: list[str]) -> bool:
            return True

        def torrents(self) -> list[dict[str, object]]:
            self.calls += 1
            state = "stoppedDL" if self.calls < 3 else "downloading"
            return [{"hash": "a", "state": state, "amount_left": 42}]

    client = Delayed()
    state: dict[str, Any] = {"paused_hashes": ["a"]}
    confirmed = guard.resume_hashes(client, state, ["a"])

    assert confirmed == ["a"]
    assert state["admitted_hashes"]["a"]["left"] == 42


def test_plan_admission_skips_a_pending_retry() -> None:
    torrents = [{"hash": "a", "state": "stoppedDL", "amount_left": 100}]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 1000,
        pending_retry={"a"},
    )
    assert plan.start == []


def test_status_is_read_only(tmp_path: Path, monkeypatch: Any, capsys: Any) -> None:
    state = tmp_path / "state.json"
    status = tmp_path / "status.json"
    monkeypatch.setattr(guard, "STATE_PATH", state)
    monkeypatch.setattr(guard, "STATUS_PATH", status)
    monkeypatch.setattr(guard.sys, "argv", ["guard", "--status"])

    assert guard.main() == 0
    assert not state.exists()
    assert not status.exists()
    assert '"state"' in capsys.readouterr().out


def test_legacy_adoption_only_takes_near_complete_cold_generations() -> None:
    torrents = [
        {
            "hash": "near",
            "state": "stoppedDL",
            "progress": 0.9995,
            "amount_left": 1024 * 1024,
            "size": 6 * guard.GiB,
            "added_on": 123,
        },
        {
            "hash": "not-cold",
            "state": "stoppedDL",
            "progress": 0.9995,
            "amount_left": 1024 * 1024,
            "size": 6 * guard.GiB,
            "added_on": 123,
        },
        {
            "hash": "too-far",
            "state": "stoppedDL",
            "progress": 0.80,
            "amount_left": 1024 * 1024,
            "size": 6 * guard.GiB,
            "added_on": 123,
        },
        {
            "hash": "too-big-left",
            "state": "stoppedDL",
            "progress": 0.9995,
            "amount_left": 2 * guard.GiB,
            "size": 6 * guard.GiB,
            "added_on": 123,
        },
        {
            "hash": "user-paused",
            "state": "pausedDL",
            "progress": 0.9995,
            "amount_left": 1024 * 1024,
            "size": 6 * guard.GiB,
            "added_on": 123,
        },
    ]
    adopted = guard.legacy_adoption_candidates(
        torrents, {"near", "too-far", "too-big-left", "user-paused"}, set(), {}
    )
    assert set(adopted) == {"near"}
    assert adopted["near"]["added_on"] == 123
    assert adopted["near"]["reason"] == "legacy-near-complete"


def test_legacy_adoption_is_pruned_when_generation_or_state_changes() -> None:
    existing = {
        "same": {"added_on": 1},
        "changed": {"added_on": 2},
        "complete": {"added_on": 3},
        "paused": {"added_on": 4},
        "gone": {"added_on": 5},
    }
    by_hash = {
        "same": {"hash": "same", "added_on": 1, "amount_left": 1, "state": "stoppedDL"},
        "changed": {"hash": "changed", "added_on": 99, "amount_left": 1, "state": "stoppedDL"},
        "complete": {"hash": "complete", "added_on": 3, "amount_left": 0, "state": "stoppedDL"},
        "paused": {"hash": "paused", "added_on": 4, "amount_left": 1, "state": "pausedDL"},
    }
    kept = guard.prune_legacy_adoptions(existing, by_hash)
    assert set(kept) == {"same"}


def test_plan_admission_accepts_an_adopted_legacy_near_complete_torrent() -> None:
    torrents = [
        {
            "hash": "near",
            "state": "stoppedDL",
            "progress": 0.9995,
            "amount_left": 1024 * 1024,
            "size": 6 * guard.GiB,
            "added_on": 123,
        }
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 2 * guard.GiB,
        cold={"near"},
        cold_due={"near"},
        owned={"near"},
    )
    assert plan.start == ["near"]


def test_plan_admission_exposes_identity_and_capacity_evidence() -> None:
    torrents = [
        {"hash": "small", "state": "stoppedDL", "amount_left": 100, "size": 1000, "added_on": 123},
        {"hash": "large", "state": "stoppedDL", "amount_left": 900, "size": 1000, "added_on": 124},
    ]
    plan = guard.plan_admission(torrents, guard.RESERVE_BYTES + 500, slots=2)
    assert plan.start == ["small"]
    small = plan.decisions["small"]
    large = plan.decisions["large"]
    assert small["candidate"] is True
    assert small["fit"] is True
    assert small["decision"] == "start"
    assert small["added_on"] == 123
    assert large["candidate"] is True
    assert large["fit"] is False
    assert large["decision"] == "skip"
    assert large["reason"] == "capacity"


def test_plan_admission_does_not_turn_unknown_left_into_zero() -> None:
    torrents = [
        {"hash": "unknown", "state": "stoppedDL", "size": 1000, "progress": None, "added_on": 1},
        {"hash": "known", "state": "stoppedDL", "amount_left": 100, "size": 1000, "added_on": 2},
    ]
    assert guard.known_amount_left(torrents[0]) is None
    plan = guard.plan_admission(torrents, guard.RESERVE_BYTES + 500, slots=2)
    assert plan.start == ["known"]
    unknown = plan.decisions["unknown"]
    assert unknown["candidate"] is True
    assert unknown["fit"] is False
    assert unknown["reason"] == "left-unknown"
    assert unknown["left"] is None
    assert guard.known_amount_left({"amount_left": "not-a-number", "size": 1000, "progress": 0.5}) is None


def test_plan_admission_unknown_active_holds_slot_and_blocks_stopped() -> None:
    torrents = [
        {"hash": "active", "state": "downloading", "size": 1000, "progress": None},
        {"hash": "stopped", "state": "stoppedDL", "amount_left": 100, "size": 1000},
    ]
    plan = guard.plan_admission(torrents, guard.RESERVE_BYTES + 500, slots=1)
    assert plan.start == []
    assert plan.stop == []
    active = plan.decisions["active"]
    assert active["decision"] == "active"
    assert active["reason"] == "left-unknown"
    assert active["fit"] is False
    stopped = plan.decisions["stopped"]
    assert stopped["reason"] == "capacity-unknown"
    assert stopped["fit"] is False


def test_plan_admission_unknown_candidates_respect_retry_and_user_hold() -> None:
    torrents = [
        {"hash": "unknown", "state": "stoppedDL", "size": 1000, "progress": None},
        {"hash": "retry", "state": "stoppedDL", "size": 1000, "progress": None},
        {"hash": "hold", "state": "pausedDL", "size": 1000, "progress": None},
    ]
    plan = guard.plan_admission(
        torrents,
        guard.RESERVE_BYTES + 500,
        slots=2,
        pending_retry={"retry"},
        owned={"unknown"},
    )
    assert plan.decisions["unknown"]["reason"] == "left-unknown"
    assert plan.decisions["unknown"]["candidate"] is True
    assert plan.decisions["retry"]["reason"] == "retry"
    assert plan.decisions["retry"]["candidate"] is False
    assert plan.decisions["hold"]["reason"] == "protected"
    assert plan.decisions["hold"]["candidate"] is False


def test_known_amount_left_rejects_ambiguous_values() -> None:
    for value in (True, False, None, -1, "1.5", "nan", float("nan"), float("inf")):
        assert guard.known_amount_left({"amount_left": value}) is None
    assert guard.known_amount_left({"amount_left": "100"}) == 100
    assert guard.known_amount_left({"amount_left": 0}) == 0
    assert guard.known_amount_left({"amount_left": True}) is None
    assert guard.known_amount_left({"size": 1000, "progress": True}) is None
    assert guard.known_amount_left({"size": 1000, "progress": math.nan}) is None
    assert guard.known_amount_left({"size": 1000, "progress": 0.5}) == 500
