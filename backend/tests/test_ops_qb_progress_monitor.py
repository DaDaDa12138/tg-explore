from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
SPEC = importlib.util.spec_from_file_location(
    "qb_progress_monitor",
    ROOT / "scripts" / "ops" / "qb_progress_monitor.py",
)
assert SPEC and SPEC.loader
monitor = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(monitor)


def test_read_env_ignores_comments_and_quotes(tmp_path: Path) -> None:
    path = tmp_path / "reaper.env"
    path.write_text(
        "# comment\nQB_URL='http://127.0.0.1:8080'\nQB_USER=admin\nQB_PASS=a=b#c\n",
        encoding="utf-8",
    )
    values = monitor.read_env(path)
    assert values["QB_URL"] == "http://127.0.0.1:8080"
    assert values["QB_PASS"] == "a=b#c"


def test_sample_is_bounded_and_read_only(tmp_path: Path, monkeypatch: Any) -> None:
    env = tmp_path / "reaper.env"
    env.write_text("QB_URL=http://qB\nQB_USER=u\nQB_PASS=p\n", encoding="utf-8")
    state = tmp_path / "state.json"
    guard = tmp_path / "guard.json"
    guard.write_text(
        json.dumps(
            {
                "free": 100,
                "reserve_bytes": 50,
                "staged": 25,
                "pressure": False,
                "qb": {"room": 50, "torrents": 3, "active": 1, "paused_hashes": 1},
            }
        ),
        encoding="utf-8",
    )
    info = [
        {
            "hash": "a" * 40,
            "state": "downloading",
            "progress": 0.5,
            "amount_left": 500,
            "size": 1000,
            "downloaded": 500,
            "availability": 1.0,
            "num_complete": 2,
            "added_on": 10,
        },
        {
            "hash": "b" * 40,
            "state": "stoppedDL",
            "progress": 0.9995,
            "amount_left": 10,
            "size": 1000,
            "downloaded": 990,
            "availability": 0.0,
            "num_complete": 0,
            "added_on": 10,
        },
        {
            "hash": "c" * 40,
            "state": "metaDL",
            "progress": 0.0,
            "amount_left": 0,
            "size": 0,
            "downloaded": 0,
            "availability": 0.0,
            "num_complete": 0,
            "added_on": 10,
        },
    ]

    class FakeQB:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def login(self) -> None:
            return None

        def get(self, _path: str) -> list[dict[str, Any]]:
            return info

    monkeypatch.setattr(monitor, "ENV_PATH", env)
    monkeypatch.setattr(monitor, "STATE_PATH", state)
    monkeypatch.setattr(monitor, "GUARD_STATUS", guard)
    monkeypatch.setattr(monitor, "REAPER_STATE", tmp_path / "reaper-state.json")
    monkeypatch.setattr(monitor, "RUNTIME_SUMMARY", tmp_path / "runtime-summary.json")
    monkeypatch.setattr(monitor, "PIPELINE_DB", tmp_path / "missing.db")
    monkeypatch.setattr(monitor, "HANDOFF_EVENTS", tmp_path / "handoff.jsonl")
    monkeypatch.setattr(monitor, "EVICTION_LOG", tmp_path / "evictions.jsonl")
    monkeypatch.setattr(monitor, "QB", FakeQB)
    row = monitor.sample()
    assert row["count"] == 3
    assert row["active_content"] == 1
    assert row["active_meta"] == 1
    assert row["near_complete"] == 1
    assert row["zero_progress"] == 0
    assert row["availability_zero"] == 2
    assert row["downloaded"] == 1490
    assert row["guard"]["room"] == 50
    assert row["top"][0]["hash"] == "b" * 12
    assert row["event_ledger"]["24h"]["accepted"] == 0
    assert row["event_ledger"]["24h"]["baseline_observed"] == 3
    assert row["event_ledger"]["coverage_start"] > 0
    assert state.exists()
    # No name, magnet, path or credential is present in the bounded sample.
    text = json.dumps(row)
    assert "QB_PASS" not in text
    assert "magnet:" not in text


def test_cohort_ledger_counts_completed_and_removed_without_attribution() -> None:
    now = 1_000_000
    info = [
        {
            "hash": "a" * 40,
            "state": "downloading",
            "progress": 0.5,
            "amount_left": 500,
            "size": 1000,
            "added_on": now - 100,
        },
        {
            "hash": "b" * 40,
            "state": "stalledDL",
            "progress": 0.999999,
            "amount_left": 0,
            "size": 1000,
            "added_on": now - 100,
        },
        {
            "hash": "c" * 40,
            "state": "stoppedDL",
            "progress": 0.1,
            "amount_left": 900,
            "size": 1000,
            "added_on": now - 100,
        },
    ]
    seen, summary = monitor.update_cohort({}, info, now)
    assert summary["24h"] == {
        "total": 3,
        "completed": 1,
        "removed_unattributed": 0,
        "active": 2,
        "completion_rate": 0.3333,
    }
    assert len(seen) == 3

    later = [
        {
            "hash": "c" * 40,
            "state": "downloading",
            "progress": 0.2,
            "amount_left": 800,
            "size": 1000,
            "added_on": now - 100,
        },
        {
            "hash": "d" * 40,
            "state": "uploading",
            "progress": 1.0,
            "amount_left": 0,
            "size": 1000,
            "added_on": now + 10,
        },
    ]
    seen2, summary2 = monitor.update_cohort({"seen": seen}, later, now + 100)
    assert summary2["24h"]["total"] == 4
    assert summary2["24h"]["completed"] == 2
    assert summary2["24h"]["removed_unattributed"] == 1
    assert summary2["24h"]["active"] == 1
    assert summary2["24h"]["completion_rate"] == 0.5
    assert seen2["a" * 40]["removed_at"] == now + 100
    assert seen2["b" * 40]["completed_at"] == now


def test_cohort_ledger_is_bounded() -> None:
    now = 2_000_000
    info = [
        {
            "hash": f"{index:040x}",
            "state": "stoppedDL",
            "progress": 0.0,
            "amount_left": 100,
            "size": 100,
            "added_on": now,
        }
        for index in range(monitor.MAX_SEEN + 5)
    ]
    seen, summary = monitor.update_cohort({}, info, now)
    assert len(seen) == monitor.MAX_SEEN
    assert summary["24h"]["total"] == monitor.MAX_SEEN



def test_pipeline_summary_is_read_only_and_counts_sent_jobs(tmp_path: Path, monkeypatch: Any) -> None:
    db = tmp_path / "jobs.db"
    with sqlite3.connect(db) as con:
        con.execute(
            "CREATE TABLE library_jobs ("
            "status TEXT, manifest_state TEXT, created_at TEXT)"
        )
        con.executemany(
            "INSERT INTO library_jobs VALUES (?, ?, datetime('now', ?))",
            [
                ("done", "sent", "-1 hour"),
                ("done", "sent", "-2 hours"),
                ("running", "none", "-3 hours"),
                ("failed", "none", "-4 hours"),
                ("done", "sent", "-2 days"),
            ],
        )
    monkeypatch.setattr(monitor, "PIPELINE_DB", db)
    row = monitor.pipeline_summary()
    assert row == {"jobs_24h": 4, "sent_24h": 2, "failed_24h": 1}
    assert monitor.pipeline_summary() is not None


def test_event_ledger_links_same_generation_handoff_job_and_cleanup() -> None:
    now = 5_000_000
    hash_ = "a" * 40
    info = [
        {
            "hash": hash_,
            "state": "downloading",
            "progress": 0.5,
            "amount_left": 500,
            "size": 1000,
            "added_on": now - 500,
        }
    ]
    handoffs = [
        {"ts": now - 100, "event": "handoff_committed", "hash": hash_, "added_on": now - 500}
    ]
    jobs = [
        {
            "torrent_hash": hash_,
            "added_on": now - 500,
            "completed_at": now - 120,
            "created_at": now - 200,
            "status": "done",
            "manifest_state": "sent",
            "files": 2,
            "files_deleted": 2,
            "manifest_sent_at": now - 50,
            "source_cleanup_at": now - 40,
        }
    ]
    ledger, summary = monitor.update_event_ledger({}, info, handoffs, jobs, [], now)
    assert summary["24h"]["accepted"] == 1
    assert summary["24h"]["completed"] == 1
    assert summary["24h"]["handoff_committed"] == 1
    assert summary["24h"]["job_created"] == 1
    assert summary["24h"]["manifest_sent"] == 1
    assert summary["24h"]["source_cleanup"] == 1
    assert summary["24h"]["completion_rate"] == 1.0
    assert ledger[hash_]["stages"]["handoff_committed"] == now - 100


def test_event_ledger_migrates_pre_coverage_accepted_to_baseline() -> None:
    now = 5_400_000
    hash_ = "f" * 40
    old = {
        hash_: {
            "generation": 100,
            "first_seen": now - 100,
            "last_seen": now - 50,
            "stages": {"accepted": now - 100, "first_effective_probe": now - 90},
        }
    }
    _, summary = monitor.update_event_ledger(old, [], [], [], [], now, baseline=True)
    assert summary["24h"]["accepted"] == 0
    assert summary["24h"]["baseline_observed"] == 1
    assert summary["24h"]["first_effective_probe"] == 1


def test_event_ledger_baseline_then_new_add() -> None:
    now = 5_000_000
    a, b, c = "1" * 40, "2" * 40, "3" * 40
    info = [
        {
            "hash": a,
            "state": "downloading",
            "progress": 0.1,
            "amount_left": 900,
            "size": 1000,
            "added_on": now - 100,
            "dlspeed": 1024,
        },
        {
            "hash": b,
            "state": "stalledDL",
            "progress": 0.1,
            "amount_left": 900,
            "size": 1000,
            "added_on": now - 100,
            "dlspeed": 0,
        },
    ]
    ledger, baseline = monitor.update_event_ledger({}, info, [], [], [], now, baseline=True)
    assert baseline["24h"]["accepted"] == 0
    assert baseline["24h"]["baseline_observed"] == 2
    assert baseline["24h"]["first_effective_probe"] == 1
    assert ledger[a]["stages"]["first_effective_probe"] == now
    assert "first_effective_probe" not in ledger[b]["stages"]

    info.append(
        {
            "hash": c,
            "state": "metaDL",
            "progress": 0.0,
            "amount_left": 0,
            "size": 0,
            "added_on": now + 60,
        }
    )
    _, later = monitor.update_event_ledger(ledger, info, [], [], [], now + 60)
    assert later["24h"]["accepted"] == 1
    assert later["24h"]["baseline_observed"] == 2


def test_event_ledger_keeps_handoff_completion_between_samples() -> None:
    now = 5_100_000
    hash_ = "b" * 40
    handoffs = [{"ts": now - 30, "hash": hash_, "added_on": now - 600}]
    jobs = [
        {
            "torrent_hash": hash_,
            "added_on": now - 600,
            "created_at": now - 200,
            "status": "done",
            "manifest_state": "sent",
            "files": 1,
            "files_deleted": 1,
            "manifest_sent_at": now - 50,
            "source_cleanup_at": now - 40,
        }
    ]
    _, summary = monitor.update_event_ledger({}, [], handoffs, jobs, [], now)
    # Handoff/job evidence without a qB observation must not invent an accepted
    # event; it may still prove handoff, manifest and cleanup for that generation.
    assert summary["24h"]["accepted"] == 0
    assert summary["24h"]["handoff_committed"] == 1
    assert summary["24h"]["manifest_sent"] == 1
    assert summary["24h"]["source_cleanup"] == 1
    assert summary["24h"]["completion_rate"] is None


def test_event_ledger_does_not_count_invalid_eviction_as_real_failure() -> None:
    now = 5_200_000
    a, b = "c" * 40, "d" * 40
    info = [
        {"hash": a, "state": "downloading", "progress": 0.2, "amount_left": 800, "size": 1000, "added_on": now - 100},
        {"hash": b, "state": "downloading", "progress": 0.2, "amount_left": 800, "size": 1000, "added_on": now - 100},
    ]
    evictions = [
        {"ts": now - 20, "hash": a, "added_on": now - 100, "status": "CONFIRMED", "reason": "stopped-dead-swarm"},
    ]
    ledger, summary = monitor.update_event_ledger({}, info, [], [], evictions, now)
    assert summary["24h"]["failed_evicted"] == 0
    assert summary["24h"]["invalid_eviction"] == 1
    assert "unknown_removed" not in ledger[a]["stages"]
    # A later snapshot removes b without any handoff/job evidence.
    _, later = monitor.update_event_ledger(ledger, [info[0]], [], [], [], now + 10)
    assert later["24h"]["unknown_removed"] == 1


def test_event_ledger_resets_on_new_generation() -> None:
    now = 5_300_000
    hash_ = "e" * 40
    old = {
        hash_: {
            "generation": 100,
            "first_seen": now - 1000,
            "last_seen": now - 900,
            "stages": {"manifest_sent": now - 800},
        }
    }
    info = [{"hash": hash_, "state": "downloading", "progress": 0.1, "amount_left": 900, "size": 1000, "added_on": 200}]
    ledger, summary = monitor.update_event_ledger(old, info, [], [], [], now)
    assert summary["24h"]["accepted"] == 1
    assert summary["24h"]["manifest_sent"] == 0
    assert ledger[hash_]["generation"] == 200
    assert "manifest_sent" not in ledger[hash_]["stages"]
    assert ledger[f"{hash_}:100"]["generation"] == 100
    assert "manifest_sent" in ledger[f"{hash_}:100"]["stages"]


def test_runtime_summary_is_bounded_and_omits_private_identifiers(
    tmp_path: Path, monkeypatch: Any
) -> None:
    now = 1_800_000_000
    reaper = tmp_path / "reaper.json"
    reaper.write_text(
        json.dumps(
            {
                "budget_events": [{"ts": now - 60, "bytes": 2048}],
                "pending_evictions": {"privatehash": {"bytes": 1024, "status": "PENDING"}},
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(monitor, "REAPER_STATE", reaper)
    row = {
        "count": 4,
        "active_content": 0,
        "states": {"stalledDL": 2},
        "active_meta": 1,
        "paused": 3,
        "zero_progress": 2,
        "availability_zero": 3,
        "downloaded": 4096,
        "delta_downloaded": 4096,
        "elapsed_seconds": 60,
        "speed_bytes": 68,
        "speed_coverage": 1.0,
        "total_size": 8192,
        "sources": {
            "qb": {"status": "fresh", "as_of": now, "age_seconds": 0, "reason": None},
            "guard": {"status": "fresh", "as_of": now, "age_seconds": 0, "reason": None},
        },
        "queue": {"total": 4, "shown": 1, "items": [{"id": "task-1", "phase": "waiting"}]},
        "top": [{"hash": "privatehash", "name": "must-not-leak"}],
        "guard": {
            "free": 9000,
            "room": 4000,
            "reserve": 5000,
            "staged": 3000,
            "active": 0,
            "paused": 3,
            "blocked": 2,
            "torrents": 4,
        },
        "pipeline": {"jobs_24h": 5, "sent_24h": 4, "failed_24h": 1},
        "event_ledger": {"24h": {"handoff_committed": 2}, "coverage_start": now - 100},
    }
    env = {
        "QB_REAPER_FAST_TURNOVER": "1",
        "QB_REAPER_FAST_MAX_DELETIONS_PER_DAY": "24",
        "QB_REAPER_FAST_MAX_BYTES_PER_DAY": "1000000",
    }
    summary = monitor.runtime_summary(row, env, now)
    assert summary["qb"]["speed_bytes"] == 68
    assert summary["qb"]["stalled"] == 2
    assert summary["budget"]["used_count"] == 1
    assert summary["budget"]["used_bytes"] == 2048
    assert summary["budget"]["pending_bytes"] == 1024
    assert summary["budget"]["blocked"] is False
    assert summary["event_ledger"]["handoff_committed_24h"] == 2
    text = json.dumps(summary)
    assert "privatehash" not in text
    assert "must-not-leak" not in text
    assert "/mnt" not in text

    target = tmp_path / "runtime" / "summary.json"
    monitor.write_runtime_summary(summary, target)
    assert target.exists()
    assert target.stat().st_size < 64 * 1024
    assert target.stat().st_mode & 0o777 == 0o640
    assert json.loads(target.read_text(encoding="utf-8")) == summary


def test_sample_speed_and_queue_use_same_generation_and_budget_evidence(
    tmp_path: Path, monkeypatch: Any
) -> None:
    now = int(time.time())
    hash_ = "a" * 40
    env = tmp_path / "reaper.env"
    env.write_text(
        "QB_URL=http://qB\nQB_USER=u\nQB_PASS=p\n"
        "QB_REAPER_FAST_TURNOVER=1\n"
        "QB_REAPER_FAST_MAX_DELETIONS_PER_DAY=1\n"
        "QB_REAPER_FAST_MAX_BYTES_PER_DAY=1000000\n",
        encoding="utf-8",
    )
    guard = tmp_path / "guard.json"
    guard.write_text(
        json.dumps({"ts": now, "free": 100, "reserve_bytes": 50, "staged": 25, "qb": {"room": 50, "torrents": 1, "active": 0, "paused_hashes": 1}}),
        encoding="utf-8",
    )
    reaper = tmp_path / "reaper.json"
    reaper.write_text(
        json.dumps(
            {
                "budget_events": [{"ts": now - 10, "bytes": 0}],
                "pending_evictions": {},
                "torrents": {
                    hash_: {
                        "added_on": 10,
                        "fast_probe_active_seconds": 700,
                        "fast_decision": "metadata-probe-timeout",
                        "fast_decision_at": now,
                        "fast_eligible": True,
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    state = tmp_path / "state.json"
    state.write_text(
        json.dumps(
            {
                "ts": now - 60,
                "speed_samples": {hash_: {"generation": 10, "downloaded": 100}},
                "seen": {},
                "ledger": {},
                "ledger_coverage_start": now - 100,
                "ledger_version": 2,
            }
        ),
        encoding="utf-8",
    )
    info = [
        {
            "hash": hash_,
            "state": "downloading",
            "progress": 0.3,
            "amount_left": 700,
            "size": 1000,
            "downloaded": 300,
            "availability": 1.0,
            "num_complete": 2,
            "added_on": 10,
        }
    ]

    class FakeQB:
        def __init__(self, *_args: Any, **_kwargs: Any) -> None:
            pass

        def login(self) -> None:
            return None

        def get(self, _path: str) -> list[dict[str, Any]]:
            return info

    monkeypatch.setattr(monitor, "ENV_PATH", env)
    monkeypatch.setattr(monitor, "STATE_PATH", state)
    monkeypatch.setattr(monitor, "GUARD_STATUS", guard)
    monkeypatch.setattr(monitor, "GUARD_STATE", tmp_path / "missing-guard-state.json")
    monkeypatch.setattr(monitor, "REAPER_STATE", reaper)
    monkeypatch.setattr(monitor, "REVIEW_FAIL_ROOT", tmp_path / "missing-fail")
    monkeypatch.setattr(monitor, "REVIEW_NEEDS_REVIEW_ROOT", tmp_path / "missing-needs-review")
    monkeypatch.setattr(monitor, "AMANE_DB", tmp_path / "missing-amane.db")
    monkeypatch.setattr(monitor, "RUNTIME_SUMMARY", tmp_path / "runtime-summary.json")
    monkeypatch.setattr(monitor, "PIPELINE_DB", tmp_path / "missing.db")
    monkeypatch.setattr(monitor, "HANDOFF_EVENTS", tmp_path / "handoff.jsonl")
    monkeypatch.setattr(monitor, "EVICTION_LOG", tmp_path / "evictions.jsonl")
    monkeypatch.setattr(monitor, "QB", FakeQB)

    row = monitor.sample()
    assert row["speed_coverage"] == 1.0
    assert row["speed_bytes"] is not None and 2 <= row["speed_bytes"] <= 4
    assert row["queue"]["total"] == 1
    assert row["queue"]["shown"] == 1
    item = row["queue"]["items"][0]
    assert item["id"] == hash_[:12]
    assert item["phase"] == "budget"
    assert item["wait_reason"] == "budget-blocked"
    assert "name" not in item
    assert row["budget"]["blocked"] is True
    assert row["budget"]["reason"] == "daily-count"
    assert row["sources"]["budget"]["status"] == "fresh"
    assert row["review"]["status"] == "unavailable"
    assert row["sources"]["review"]["status"] == "unavailable"


def test_queue_wait_reason_never_guesses_from_guard_counts() -> None:
    torrent = {"state": "stoppedDL", "added_on": 100, "dlspeed": 0}
    budget = {"blocked": False}
    guard = {"active": 0, "blocked": 0}
    assert monitor._wait_reason(torrent, None, budget, guard, guard_trusted=True) == (
        "waiting",
        "unknown",
    )
    assert monitor._wait_reason(
        torrent,
        None,
        budget,
        guard,
        guard_decision="guard-slot",
        guard_trusted=True,
    ) == ("waiting", "guard-slot")
    assert monitor._wait_reason(
        torrent,
        None,
        budget,
        guard,
        guard_decision="guard-blocked",
        guard_trusted=True,
    ) == ("waiting", "guard-blocked")


def test_queue_requires_trusted_same_generation_reaper_budget() -> None:
    torrent = {"hash": "a" * 40, "state": "downloading", "added_on": 100, "dlspeed": 0}
    record = {
        "added_on": 100,
        "fast_decision": "swarm-incomplete",
        "fast_eligible": True,
        "fast_decision_at": 990,
    }
    now = 1000
    assert monitor._wait_reason(
        torrent,
        record,
        {"blocked": True},
        {},
        now=now,
        reaper_trusted=True,
        budget_trusted=True,
    ) == ("budget", "budget-blocked")
    assert monitor._wait_reason(
        torrent,
        record,
        {"blocked": False},
        {},
        now=now,
        reaper_trusted=True,
        budget_trusted=True,
    ) == ("budget", "eviction-eligible")
    assert monitor._wait_reason(
        torrent,
        record,
        {"blocked": False},
        {},
        now=now,
        pending_evictions={"op": {"hash": "a" * 40, "added_on": 100}},
        reaper_trusted=True,
        budget_trusted=True,
    ) == ("budget", "eviction-pending")
    assert monitor._wait_reason(
        torrent,
        record,
        {"blocked": False},
        {},
        now=now,
        reaper_trusted=True,
        budget_trusted=False,
    ) == ("waiting", "unknown")
    assert monitor._wait_reason(
        torrent,
        {**record, "fast_eligible": False},
        {"blocked": True},
        {},
        now=now,
        reaper_trusted=True,
        budget_trusted=True,
    ) == ("trial", "active-no-progress")
    assert monitor._wait_reason(
        torrent,
        {"added_on": 99, "fast_decision": "swarm-incomplete", "fast_eligible": True},
        {"blocked": True},
        {},
        now=now,
        reaper_trusted=True,
        budget_trusted=True,
    ) == ("trial", "active-no-progress")
    assert monitor._wait_reason(
        {"state": "downloading", "added_on": 100},
        None,
        {"blocked": False},
        {},
    ) == ("other", "speed-unknown")


def test_queue_guard_decision_uses_generation() -> None:
    guard_state = {
        "admission": {
            "at": 300,
            "decisions": {
                "a" * 40: {
                    "added_on": 200,
                    "decision": "skip",
                    "reason": "slot",
                }
            },
        }
    }
    assert monitor._guard_decision("a" * 40, 200, guard_state, True) == "guard-slot"
    assert monitor._guard_decision("a" * 40, 201, guard_state, True) is None
    guard_state["admission"]["decisions"]["a" * 40]["decision"] = "start"
    guard_state["admission"]["decisions"]["a" * 40]["reason"] = "selected"
    assert monitor._guard_decision("a" * 40, 200, guard_state, True) == "guard-selected"
    assert monitor._guard_decision("a" * 40, 200, guard_state, False) is None


def test_review_snapshot_counts_fixed_video_dirs_without_names(
    tmp_path: Path, monkeypatch: Any
) -> None:
    fail = tmp_path / "fail"
    needs = tmp_path / "needs_review"
    (fail / "META-001").mkdir(parents=True)
    (fail / "UNKNOWN-002").mkdir()
    (fail / "empty-dir").mkdir()
    (fail / "META-001" / "secret-name.mp4").write_bytes(b"x" * 100)
    (fail / "META-001" / "extra.nfo").write_text("ignored", encoding="utf-8")
    (fail / "UNKNOWN-002" / "another.mkv").write_bytes(b"y" * 200)
    (fail / "UNKNOWN-002" / "nested").mkdir()
    (fail / "UNKNOWN-002" / "nested" / "ignored.mp4").write_bytes(b"z")
    (needs / "OTHER-003").mkdir(parents=True)
    (needs / "OTHER-003" / "third.mp4").write_bytes(b"w" * 50)
    os.utime(fail / "META-001", (1_800_000_000, 1_800_000_000))
    db = tmp_path / "amane.db"
    con = sqlite3.connect(db)
    con.execute(
        "CREATE TABLE tasks (id INTEGER PRIMARY KEY, type TEXT, status TEXT, "
        "payload TEXT, error TEXT, finished_at TEXT)"
    )
    con.execute(
        "INSERT INTO tasks (type, status, payload, error, finished_at) VALUES (?, ?, ?, ?, ?)",
        (
            "SCRAPE",
            "FAILED",
            json.dumps({"number": "META-001"}),
            "未找到 META-001 的元数据",
            (fail / "META-001").stat().st_mtime,
        ),
    )
    con.commit()
    con.close()
    monkeypatch.setattr(monitor, "REVIEW_FAIL_ROOT", fail)
    monkeypatch.setattr(monitor, "REVIEW_NEEDS_REVIEW_ROOT", needs)
    monkeypatch.setattr(monitor, "AMANE_DB", db)

    review, meta = monitor.review_snapshot(1_800_000_000)
    assert review["status"] == "fresh"
    assert review["complete"] is True
    assert review["logical_bytes_complete"] is True
    assert meta["status"] == "fresh"
    assert review["count"] == 3
    assert review["media_files"] == 3
    assert review["logical_bytes"] == 350
    assert review["logical_bytes_complete"] is True
    assert review["complete"] is True
    assert review["exclusive_bytes"] is None
    assert review["physical_status"] == "unknown"
    assert review["categories"] == {"metadata_missing": 1, "failed_other": 0, "unknown": 2}
    assert len(review["items"]) == 3
    dumped = json.dumps(review, ensure_ascii=False)
    assert "secret-name" not in dumped
    assert str(fail) not in dumped
    assert "META-001" not in dumped


def test_review_snapshot_distinguishes_missing_and_partial(tmp_path: Path, monkeypatch: Any) -> None:
    fail = tmp_path / "missing-fail"
    needs = tmp_path / "missing-needs"
    monkeypatch.setattr(monitor, "REVIEW_FAIL_ROOT", fail)
    monkeypatch.setattr(monitor, "REVIEW_NEEDS_REVIEW_ROOT", needs)
    monkeypatch.setattr(monitor, "AMANE_DB", tmp_path / "missing.db")
    review, meta = monitor.review_snapshot(1_800_000_000)
    assert review["status"] == "unavailable"
    assert review["count"] is None
    assert meta["reason"] == "missing-root"

    needs.mkdir()
    (needs / "ONE").mkdir()
    (needs / "ONE" / "video.mp4").write_bytes(b"x" * 10)
    review, meta = monitor.review_snapshot(1_800_000_000)
    assert review["status"] == "partial"
    assert review["count"] == 1
    assert review["categories"] is None
    assert review["items"][0]["category"] == "unknown"
    assert review["items"][0]["id"].startswith("r1")
    assert review["complete"] is False
    assert review["logical_bytes_complete"] is False
