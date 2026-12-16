"""Runtime summary is a bounded, read-only bridge; stale data must not become zero."""
from __future__ import annotations

import json
import time
from pathlib import Path


def _summary(now: int) -> dict:
    return {
        "schema_version": 1,
        "generated_at": now,
        "source": "qb-progress-monitor",
        "qb": {
            "count": 9,
            "active_content": 0,
            "stalled": 1,
            "active_meta": 1,
            "waiting": 8,
            "zero_progress": 7,
            "availability_zero": 7,
            "downloaded_bytes": 123,
            "delta_downloaded_bytes": 0,
            "speed_bytes": 0,
            "total_size_bytes": 456,
        },
        "guard": {
            "free_bytes": 1000,
            "room_bytes": 500,
            "reserve_bytes": 200,
            "staged_bytes": 300,
            "active": 0,
            "waiting": 2,
            "blocked": 1,
            "torrents": 9,
        },
        "budget": {
            "enabled": True,
            "max_day": 24,
            "used_count": 2,
            "max_bytes": 1000,
            "used_bytes": 300,
            "pending_bytes": 0,
            "blocked": False,
            "reason": None,
        },
        "pipeline": {"jobs_24h": 3, "sent_24h": 2, "failed_24h": 0},
        "event_ledger": {"handoff_committed_24h": 1, "coverage_start": now - 100},
    }


def _write(settings, payload: dict) -> None:
    folder = settings.data_dir / "runtime"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "summary.json").write_text(json.dumps(payload), encoding="utf-8")


def test_runtime_summary_requires_login(client):
    response = client.get("/api/runtime-summary")
    assert response.status_code == 401


def test_runtime_summary_missing_is_unavailable(client, admin, settings):
    response = client.get("/api/runtime-summary")
    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "unavailable"
    assert body["data"] is None
    assert body["generated_at"] is None


def test_runtime_summary_fresh(client, admin, settings):
    now = int(time.time())
    _write(settings, _summary(now))
    body = client.get("/api/runtime-summary").json()
    assert body["status"] == "fresh"
    assert body["generated_at"].endswith("Z")
    assert body["data"]["qb"]["count"] == 9
    assert body["data"]["budget"]["blocked"] is False
    assert body["data"]["pipeline"]["sent_24h"] == 2
    assert body["message"] is None


def test_runtime_summary_stale_and_future(client, admin, settings):
    old = int(time.time()) - 20 * 60
    _write(settings, _summary(old))
    body = client.get("/api/runtime-summary").json()
    assert body["status"] == "stale"
    assert body["age_seconds"] >= 15 * 60

    future = int(time.time()) + 20 * 60
    _write(settings, _summary(future))
    body = client.get("/api/runtime-summary").json()
    assert body["status"] == "invalid"
    assert body["data"] is None


def test_runtime_summary_invalid_and_missing_fields(client, admin, settings):
    folder = Path(settings.data_dir) / "runtime"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "summary.json").write_text("{not json", encoding="utf-8")
    body = client.get("/api/runtime-summary").json()
    assert body["status"] == "invalid"

    payload = _summary(int(time.time()))
    payload["qb"].pop("active_content")
    _write(settings, payload)
    body = client.get("/api/runtime-summary").json()
    assert body["status"] == "fresh"
    assert body["data"]["qb"]["active_content"] is None
    assert "部分字段缺失" in (body["message"] or "")

    payload = _summary(int(time.time()))
    payload["schema_version"] = 2
    _write(settings, payload)
    body = client.get("/api/runtime-summary").json()
    assert body["status"] == "invalid"


def test_runtime_summary_rejects_oversized_file(client, admin, settings):
    folder = settings.data_dir / "runtime"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "summary.json").write_text("x" * (64 * 1024 + 1), encoding="utf-8")
    body = client.get("/api/runtime-summary").json()
    assert body["status"] == "invalid"
    assert body["data"] is None
