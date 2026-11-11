from __future__ import annotations

import importlib.util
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
            {"hash": "b", "state": "downloading", "size": guard.MAX_SINGLE_BYTES + 1},
        ]
    )
    state: dict[str, Any] = {}

    guard.enforce_limits(client, client.torrents(), state)

    assert client.stopped == ["b"]
    assert state["blocked_hashes"] == ["b"]
