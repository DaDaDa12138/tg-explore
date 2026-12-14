from __future__ import annotations

import importlib.util
import json
import sqlite3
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
