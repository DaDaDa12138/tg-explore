from __future__ import annotations

import importlib.util
import json
from pathlib import Path

MODULE_PATH = (
    Path(__file__).resolve().parents[2] / "scripts" / "ops" / "qb_meta_warmup.py"
)
spec = importlib.util.spec_from_file_location("qb_meta_warmup", MODULE_PATH)
assert spec and spec.loader
warmup = importlib.util.module_from_spec(spec)
spec.loader.exec_module(warmup)


def test_blind_hashes_lists_only_metadata_less_incomplete_torrents() -> None:
    torrents = [
        {"hash": "a" * 40, "size": 0, "state": "queuedDL"},
        {"hash": "b" * 40, "size": 1024, "state": "downloading"},
        {"hash": "c" * 40, "size": 0, "state": "stoppedUP"},
        {"hash": "", "size": 0, "state": "queuedDL"},
        "junk",
    ]
    assert warmup.blind_hashes(torrents) == ["a" * 40]


def test_known_hashes_skips_blind_and_complete_torrents() -> None:
    torrents = [
        {"hash": "a" * 40, "size": 1024, "state": "downloading"},
        {"hash": "b" * 40, "size": 0, "state": "queuedDL"},
        {"hash": "c" * 40, "size": 1024, "state": "stoppedUP"},
        {"hash": "d" * 40, "size": 1024, "state": "queuedDL"},
    ]
    assert warmup.known_hashes(torrents) == ["a" * 40, "d" * 40]


def test_widened_never_narrows_the_current_preferences() -> None:
    prefs = {"max_active_downloads": 20, "max_active_torrents": 3}
    values = warmup.widened(prefs, 12, 1048576)
    assert values == {
        "max_active_downloads": 20,
        "max_active_torrents": 12,
        "dl_limit": 1048576,
    }


def test_widened_raises_a_single_slot_to_the_warmup_width() -> None:
    values = warmup.widened(
        {"max_active_downloads": 1, "max_active_torrents": 3}, 12, 1048576
    )
    assert values["max_active_downloads"] == 12
    assert values["max_active_torrents"] == 12


def test_restored_returns_the_original_slot_and_rate() -> None:
    original = {
        "max_active_downloads": 1,
        "max_active_torrents": 3,
        "dl_limit": 0,
        "other": 5,
    }
    assert warmup.restored(original) == {
        "max_active_downloads": 1,
        "max_active_torrents": 3,
        "dl_limit": 0,
    }


def test_keep_guard_skips_the_suspension(monkeypatch, tmp_path) -> None:
    def fake_api(path: str, data: dict[str, str] | None = None) -> bytes:
        if path == "/api/v2/torrents/info":
            return json.dumps(
                [{"hash": "a" * 40, "size": 0, "state": "queuedDL"}]
            ).encode()
        if path == "/api/v2/app/preferences":
            return json.dumps(
                {"max_active_downloads": 1, "max_active_torrents": 3, "dl_limit": 0}
            ).encode()
        if path == "/api/v2/app/setPreferences":
            return b""
        raise AssertionError(path)

    def fail_suspend() -> bool:
        raise AssertionError("--keep-guard must not stop the capacity guard")

    monkeypatch.setattr(warmup, "login", lambda: None)
    monkeypatch.setattr(warmup, "api", fake_api)
    monkeypatch.setattr(warmup, "REPORT", tmp_path / "report.json")
    monkeypatch.setattr(warmup, "POLL", 0)
    monkeypatch.setattr(warmup, "suspend_guard", fail_suspend)
    monkeypatch.setattr(warmup, "stop_hashes", lambda hashes: None)
    monkeypatch.setattr(warmup, "start_hashes", lambda hashes: None)
    assert warmup.run(12, 1048576, 1, 1, keep_guard=True) == 0


def test_dry_run_lists_blind_torrents_without_touching_preferences(
    monkeypatch, tmp_path
) -> None:
    calls: list[str] = []

    def fake_api(path: str, data: dict[str, str] | None = None) -> bytes:
        calls.append(path)
        if path == "/api/v2/torrents/info":
            return json.dumps(
                [{"hash": "a" * 40, "size": 0, "state": "queuedDL"}]
            ).encode()
        raise AssertionError("dry run must not change preferences")

    monkeypatch.setattr(warmup, "login", lambda: None)
    monkeypatch.setattr(warmup, "api", fake_api)
    monkeypatch.setattr(warmup, "REPORT", tmp_path / "report.json")
    assert warmup.run(12, 1048576, 60, 30, dry_run=True) == 0
    assert calls == ["/api/v2/torrents/info"]


def test_preferences_are_restored_when_the_wait_fails(monkeypatch, tmp_path) -> None:
    state = {"info_calls": 0}
    written: list[dict[str, int]] = []

    def fake_api(path: str, data: dict[str, str] | None = None) -> bytes:
        if path == "/api/v2/torrents/info":
            state["info_calls"] += 1
            if state["info_calls"] == 1:
                return json.dumps(
                    [{"hash": "a" * 40, "size": 0, "state": "queuedDL"}]
                ).encode()
            raise RuntimeError("connection lost")
        if path == "/api/v2/app/preferences":
            return json.dumps(
                {"max_active_downloads": 1, "max_active_torrents": 3, "dl_limit": 0}
            ).encode()
        if path == "/api/v2/app/setPreferences":
            assert data is not None
            written.append(json.loads(data["json"]))
            return b""
        raise AssertionError(path)

    events: list[str] = []

    def fake_suspend() -> bool:
        events.append("suspend")
        return True

    def fake_resume(suspended: bool) -> None:
        assert suspended is True
        events.append("resume")

    monkeypatch.setattr(warmup, "login", lambda: None)
    monkeypatch.setattr(warmup, "api", fake_api)
    monkeypatch.setattr(warmup, "REPORT", tmp_path / "report.json")
    monkeypatch.setattr(warmup, "POLL", 0)
    original_write_state = warmup._write_state

    def record_state(data: dict) -> None:
        events.append("state")
        original_write_state(data)

    monkeypatch.setattr(warmup, "_write_state", record_state)
    monkeypatch.setattr(warmup, "guard_active", lambda: True)
    monkeypatch.setattr(warmup, "suspend_guard", fake_suspend)
    monkeypatch.setattr(warmup, "resume_guard", fake_resume)
    monkeypatch.setattr(warmup, "stop_hashes", lambda hashes: events.append("stop"))
    monkeypatch.setattr(warmup, "start_hashes", lambda hashes: events.append("start"))
    try:
        warmup.run(12, 1048576, 60, 30)
    except RuntimeError:
        pass
    assert written[0]["max_active_downloads"] == 12
    assert written[-1] == {
        "max_active_downloads": 1,
        "max_active_torrents": 3,
        "dl_limit": 0,
    }
    # The guard goes down before the slots open and comes back after the single
    # slot is restored, never while twelve downloads are running.  Known
    # torrents are stopped first so the widened slots go to the blind magnets.
    # AUD-001: the recovery record must exist before the first side effect, so a
    # SIGKILL between `systemctl stop` and the write cannot leave the guard down.
    assert events == ["state", "suspend", "stop", "start", "resume"]


def test_stuck_magnet_is_rotated_out_and_every_target_gets_a_turn(
    monkeypatch, tmp_path
) -> None:
    stuck = "a" * 40
    arriving = "b" * 40
    state = {"info_calls": 0}
    stopped: list[list[str]] = []
    started: list[list[str]] = []

    class Clock:
        now = 1000.0

        def time(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.now += max(seconds, 10.0)

    clock = Clock()

    def fake_api(path: str, data: dict[str, str] | None = None) -> bytes:
        if path == "/api/v2/torrents/info":
            state["info_calls"] += 1
            if state["info_calls"] == 1:
                return json.dumps(
                    [
                        {"hash": stuck, "size": 0, "state": "queuedDL"},
                        {"hash": arriving, "size": 0, "state": "queuedDL"},
                    ]
                ).encode()
            late = state["info_calls"] >= 4
            return json.dumps(
                [
                    {"hash": stuck, "size": 0, "state": "metaDL"},
                    {
                        "hash": arriving,
                        "size": 4096 if late else 0,
                        "state": "downloading" if late else "metaDL",
                    },
                ]
            ).encode()
        if path == "/api/v2/app/preferences":
            return json.dumps(
                {"max_active_downloads": 1, "max_active_torrents": 3, "dl_limit": 0}
            ).encode()
        if path == "/api/v2/app/setPreferences":
            return b""
        raise AssertionError(path)

    monkeypatch.setattr(warmup, "login", lambda: None)
    monkeypatch.setattr(warmup, "api", fake_api)
    monkeypatch.setattr(warmup, "REPORT", tmp_path / "report.json")
    monkeypatch.setattr(warmup, "POLL", 10)
    monkeypatch.setattr(warmup, "time", clock)
    monkeypatch.setattr(warmup, "suspend_guard", lambda: True)
    monkeypatch.setattr(warmup, "resume_guard", lambda suspended: None)
    monkeypatch.setattr(warmup, "stop_hashes", lambda hashes: stopped.append(list(hashes)))
    monkeypatch.setattr(warmup, "start_hashes", lambda hashes: started.append(list(hashes)))

    assert warmup.run(12, 1048576, 600, 180, rotate=25) == 0
    released = [torrent_hash for batch in stopped for torrent_hash in batch]
    # The magnet that never answers is handed its slot back after ROTATE
    # seconds, and the one that answers is stopped as soon as metadata lands,
    # so a twelve-slot pass walks the whole backlog instead of parking on the
    # first twelve dead swarms.
    assert stuck in released
    assert arriving in released
    assert set(started[-1]) == {stuck, arriving}


def test_cold_hashes_reads_the_parked_queue(tmp_path) -> None:
    cold = tmp_path / "cold.json"
    cold.write_text(json.dumps({"a" * 40: {"reason": "rotate-slow"}, "b" * 40: {}}))
    assert warmup.cold_hashes(cold) == {"a" * 40, "b" * 40}
    assert warmup.cold_hashes(tmp_path / "missing.json") == set()


def test_startable_known_leaves_cold_parked_torrents_alone() -> None:
    cold_hash = "c" * 40
    warm = "d" * 40
    torrents = [
        {"hash": cold_hash, "size": 1024, "state": "stoppedDL"},
        {"hash": warm, "size": 1024, "state": "queuedDL"},
    ]
    assert warmup.startable_known(torrents, {cold_hash}) == [warm]


def test_warmup_does_not_restart_cold_parked_torrents(monkeypatch, tmp_path) -> None:
    cold_hash = "c" * 40
    blind = "e" * 40
    stopped: list[list[str]] = []
    started: list[list[str]] = []

    class Clock:
        now = 1000.0

        def time(self) -> float:
            return self.now

        def sleep(self, seconds: float) -> None:
            self.now += max(seconds, 10.0)

    clock = Clock()
    cold = tmp_path / "cold.json"
    cold.write_text(json.dumps({cold_hash: {"reason": "rotate-slow-1024Bps"}}))

    def fake_api(path: str, data: dict[str, str] | None = None) -> bytes:
        if path == "/api/v2/torrents/info":
            return json.dumps(
                [
                    {"hash": cold_hash, "size": 8 << 30, "state": "stoppedDL"},
                    {"hash": blind, "size": 0, "state": "queuedDL"},
                ]
            ).encode()
        if path == "/api/v2/app/preferences":
            return json.dumps(
                {"max_active_downloads": 1, "max_active_torrents": 3, "dl_limit": 0}
            ).encode()
        if path == "/api/v2/app/setPreferences":
            return b""
        raise AssertionError(path)

    monkeypatch.setattr(warmup, "login", lambda: None)
    monkeypatch.setattr(warmup, "api", fake_api)
    monkeypatch.setattr(warmup, "REPORT", tmp_path / "report.json")
    monkeypatch.setattr(warmup, "COLD_PATH", cold)
    monkeypatch.setattr(warmup, "POLL", 10)
    monkeypatch.setattr(warmup, "time", clock)
    monkeypatch.setattr(warmup, "suspend_guard", lambda: True)
    monkeypatch.setattr(warmup, "resume_guard", lambda suspended: None)
    monkeypatch.setattr(warmup, "stop_hashes", lambda hashes: stopped.append(list(hashes)))
    monkeypatch.setattr(warmup, "start_hashes", lambda hashes: started.append(list(hashes)))

    assert warmup.run(2, 1048576, 60, 30, rotate=20) == 0
    # The reaper parked that torrent on purpose and owns its retry clock; the
    # warm-up must not hand it the single download slot back.
    assert all(cold_hash not in batch for batch in stopped + started)
    assert cold_hash not in {h for batch in started for h in batch}



# --- AUD-001: a killed warm-up must not leave the guard down -----------------


def test_interrupted_warmup_restores_prefs_torrents_and_guard(monkeypatch, tmp_path):
    monkeypatch.setattr(warmup, "REPORT", tmp_path / "report.json")
    monkeypatch.setattr(warmup, "COLD_PATH", tmp_path / "cold.json")
    monkeypatch.setattr(warmup, "_pid_alive", lambda pid: False)
    torrent_hash = "a" * 40
    warmup._write_state(
        {
            "pid": 424242,
            "prefs": {"max_active_downloads": 1, "max_active_torrents": 3, "dl_limit": 0},
            "guard_suspended": True,
            "restart": [torrent_hash],
        }
    )
    written: list[dict[str, int]] = []
    started: list[str] = []
    resumed: list[bool] = []

    def fake_api(path: str, data: dict[str, str] | None = None) -> bytes:
        assert path == "/api/v2/torrents/info"
        return json.dumps(
            [{"hash": torrent_hash, "size": 0, "state": "queuedDL"}]
        ).encode()

    monkeypatch.setattr(warmup, "api", fake_api)
    monkeypatch.setattr(warmup, "set_prefs", lambda values: written.append(values))
    monkeypatch.setattr(warmup, "start_hashes", lambda hashes: started.extend(hashes))
    monkeypatch.setattr(
        warmup, "resume_guard", lambda suspended: resumed.append(suspended) or True
    )
    assert warmup.recover_interrupted() is True
    assert written == [{"max_active_downloads": 1, "max_active_torrents": 3, "dl_limit": 0}]
    assert started == [torrent_hash]
    assert resumed == [True]
    assert not warmup.state_path().exists(), "state must be cleared after a full restore"


def test_recovery_leaves_a_live_warmup_alone(monkeypatch, tmp_path):
    monkeypatch.setattr(warmup, "REPORT", tmp_path / "report.json")
    monkeypatch.setattr(warmup, "_pid_alive", lambda pid: True)
    warmup._write_state(
        {"pid": 424242, "prefs": {"max_active_downloads": 1}, "guard_suspended": True}
    )
    monkeypatch.setattr(
        warmup, "set_prefs", lambda values: (_ for _ in ()).throw(AssertionError(values))
    )
    assert warmup.recover_interrupted() is False
    assert warmup.state_path().exists(), "a running warm-up still owns its state"


def test_recovery_keeps_state_when_preferences_cannot_be_restored(monkeypatch, tmp_path):
    monkeypatch.setattr(warmup, "REPORT", tmp_path / "report.json")
    monkeypatch.setattr(warmup, "_pid_alive", lambda pid: False)
    warmup._write_state(
        {
            "pid": 424242,
            "prefs": {"max_active_downloads": 1, "max_active_torrents": 3, "dl_limit": 0},
            "guard_suspended": True,
        }
    )

    def fail(values: dict[str, int]) -> None:
        raise RuntimeError("qBittorrent is not answering")

    monkeypatch.setattr(warmup, "set_prefs", fail)
    assert warmup.recover_interrupted() is False
    assert warmup.state_path().exists(), "an unfinished restore must be retried"


def test_second_warmup_does_not_touch_the_running_one(monkeypatch, tmp_path):
    import fcntl

    monkeypatch.setattr(warmup, "REPORT", tmp_path / "report.json")
    lock = warmup.lock_path()
    lock.parent.mkdir(parents=True, exist_ok=True)
    handle = lock.open("w")
    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    calls: list[str] = []
    monkeypatch.setattr(warmup, "login", lambda: calls.append("login"))
    try:
        assert warmup.run(12, 1048576, 1, 1) == 0
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()
    assert calls == [], "the second instance must not log in or change anything"


def test_recovery_does_not_restart_a_user_paused_or_cold_torrent(monkeypatch, tmp_path):
    """AUD-001/007: recovery restores only what the warm-up itself stopped."""
    monkeypatch.setattr(warmup, "REPORT", tmp_path / "report.json")
    cold = tmp_path / "cold.json"
    cold.write_text(json.dumps({"c" * 40: {"reason": "rotate-slow"}}))
    monkeypatch.setattr(warmup, "COLD_PATH", cold)
    monkeypatch.setattr(warmup, "_pid_alive", lambda pid: False)
    warmup._write_state(
        {
            "pid": 424242,
            "prefs": {"max_active_downloads": 1, "max_active_torrents": 3, "dl_limit": 0},
            "guard_suspended": True,
            "restart": ["a" * 40, "b" * 40, "c" * 40],
        }
    )
    started: list[str] = []

    def fake_api(path: str, data: dict[str, str] | None = None) -> bytes:
        return json.dumps(
            [
                {"hash": "a" * 40, "size": 1024, "state": "stoppedDL"},
                {"hash": "b" * 40, "size": 1024, "state": "queuedDL"},
                {"hash": "c" * 40, "size": 1024, "state": "queuedDL"},
            ]
        ).encode()

    monkeypatch.setattr(warmup, "api", fake_api)
    monkeypatch.setattr(warmup, "set_prefs", lambda values: None)
    monkeypatch.setattr(warmup, "start_hashes", lambda hashes: started.extend(hashes))
    monkeypatch.setattr(warmup, "resume_guard", lambda suspended: True)

    assert warmup.recover_interrupted() is True
    assert started == ["b" * 40], "user-paused and cold-parked torrents must stay stopped"
    assert not warmup.state_path().exists()


def test_recovery_keeps_state_when_the_guard_cannot_be_started(monkeypatch, tmp_path):
    monkeypatch.setattr(warmup, "REPORT", tmp_path / "report.json")
    monkeypatch.setattr(warmup, "COLD_PATH", tmp_path / "cold.json")
    monkeypatch.setattr(warmup, "_pid_alive", lambda pid: False)
    warmup._write_state(
        {"pid": 424242, "prefs": {}, "guard_suspended": True, "restart": []}
    )
    monkeypatch.setattr(warmup, "resume_guard", lambda suspended: False)
    assert warmup.recover_interrupted() is False
    assert warmup.state_path().exists(), "a down guard must be retried next run"
