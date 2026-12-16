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
            "other": 0,
            "zero_progress": 7,
            "progress_unknown": 0,
            "availability_zero": 7,
            "availability_unknown": 0,
            "downloaded_bytes": 123,
            "delta_downloaded_bytes": 0,
            "speed_bytes": 0,
            "speed_coverage": 1.0,
            "speed_elapsed_seconds": 60,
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
            "remaining_bytes": 700,
            "blocked": False,
            "reason": None,
        },
        "pipeline": {"jobs_24h": 3, "sent_24h": 2, "failed_24h": 0},
        "event_ledger": {"handoff_committed_24h": 1, "coverage_start": now - 100},
        "sources": {
            "qb": {"status": "fresh", "as_of": now, "age_seconds": 0, "reason": None},
            "guard": {"status": "fresh", "as_of": now, "age_seconds": 0, "reason": None},
            "budget": {"status": "fresh", "as_of": now, "age_seconds": 0, "reason": None},
        },
        "review": {
            "status": "fresh",
            "as_of": now,
            "count": 5,
            "shown": 2,
            "media_files": 5,
            "logical_bytes": 1000,
            "logical_bytes_complete": True,
            "complete": True,
            "exclusive_bytes": None,
            "physical_status": "unknown",
            "categories": {
                "metadata_missing": 3,
                "organize_failed": 0,
                "processing": 0,
                "failed_other": 0,
                "unknown": 2,
            },
            "oldest_wait_seconds": 3600,
            "items": [
                {
                    "id": "review-1",
                    "category": "metadata_missing",
                    "files": 1,
                    "logical_bytes": 600,
                    "wait_seconds": 3600,
                    "identity_verified": False,
                    "task_id": 48500,
                    "task_type": "SCRAPE",
                    "task_status": "FAILED",
                    "task_finished_at": now - 3600,
                    "task_root_id": 48498,
                    "task_chain_state": "metadata_missing",
                    "task_evidence": "task-chain",
                    "recovery_available": False,
                    "recovery_condition": "requires-metadata-source",
                    "extra_write_bytes": None,
                    "source_retained": True,
                    "cleanup_confirmed": False,
                    "receipt_stage": "diagnosis",
                },
                {
                    "id": "review-2",
                    "category": "unknown",
                    "files": 1,
                    "logical_bytes": 400,
                    "wait_seconds": 1800,
                    "task_evidence": "none",
                    "task_chain_state": "none",
                    "recovery_condition": "insufficient-evidence",
                },
            ],
        },
        "capacity": {
            "as_of": now,
            "free_bytes": 1000,
            "room_bytes": 500,
            "reserve_bytes": 200,
            "staged_bytes": 300,
            "slots": 1,
            "active": 0,
            "candidate_count": 3,
            "capacity_fit_count": 1,
            "startable_count": 0,
            "smallest_left_bytes": 600,
            "gap_bytes": 100,
            "blocked_reasons": {"capacity": 2, "slot": 1},
        },
        "queue": {
            "total": 2,
            "shown": 2,
            "items": [
                {
                    "id": "abcdef123456",
                    "state": "stoppedDL",
                    "phase": "waiting",
                    "wait_reason": "slot-waiting",
                    "progress": 0.25,
                    "left_bytes": 300,
                    "downloaded_bytes": 100,
                    "speed_bytes": 0,
                    "seeds": 2,
                    "availability": 1.2,
                    "probe_active_seconds": 900,
                    "added_at": now - 3600,
                },
                {
                    "id": "task-2",
                    "state": "metaDL",
                    "phase": "metadata",
                    "wait_reason": "metadata",
                    "progress": None,
                    "left_bytes": 0,
                    "downloaded_bytes": 0,
                    "speed_bytes": 0,
                    "seeds": 0,
                    "availability": 0.0,
                    "probe_active_seconds": 600,
                    "added_at": now - 1800,
                },
            ],
        },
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
    assert body["data"]["review"]["count"] == 5
    assert body["data"]["review"]["exclusive_bytes"] is None
    assert body["data"]["review"]["physical_status"] == "unknown"
    assert body["data"]["review"]["complete"] is True
    assert body["data"]["review"]["logical_bytes_complete"] is True
    item = body["data"]["review"]["items"][0]
    assert item["task_id"] == 48500
    assert item["task_chain_state"] == "metadata_missing"
    assert item["task_evidence"] == "task-chain"
    assert item["recovery_available"] is False
    assert item["extra_write_bytes"] is None
    assert item["source_retained"] is True
    assert item["cleanup_confirmed"] is False
    assert body["data"]["capacity"]["capacity_fit_count"] == 1
    assert body["data"]["capacity"]["startable_count"] == 0
    assert body["data"]["capacity"]["blocked_reasons"]["capacity"] == 2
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


def test_runtime_summary_rejects_huge_time_and_bad_queue(client, admin, settings):
    payload = _summary(10**18)
    _write(settings, payload)
    body = client.get("/api/runtime-summary").json()
    assert body["status"] == "invalid"
    assert body["generated_at"] is None

    payload = _summary(int(time.time()))
    payload["queue"]["items"][0]["id"] = "safe-id-1"
    payload["queue"]["items"][0]["wait_reason"] = "raw /secret/path"
    payload["queue"]["items"].append({"id": "../../private", "phase": "waiting"})
    _write(settings, payload)
    body = client.get("/api/runtime-summary").json()
    assert body["data"]["queue"]["items"][0]["wait_reason"] == "other"
    assert "raw /secret/path" not in json.dumps(body)
    assert "../../private" not in json.dumps(body)


def test_runtime_summary_source_degradation_is_not_fresh(client, admin, settings):
    payload = _summary(int(time.time()))
    payload["sources"]["guard"] = {
        "status": "stale",
        "as_of": int(time.time()) - 3600,
        "age_seconds": 3600,
        "reason": "stale",
    }
    _write(settings, payload)
    body = client.get("/api/runtime-summary").json()
    assert body["status"] == "stale"
    assert "部分数据源" in (body["message"] or "")


def test_runtime_summary_review_sanitizes_paths_and_partial_source(client, admin, settings):
    payload = _summary(int(time.time()))
    payload["review"]["items"][0]["id"] = "../../private"
    payload["review"]["items"][1]["category"] = "raw /secret/path"
    payload["review"]["items"][1]["logical_bytes"] = 10**30
    payload["review"]["items"][1]["task_chain_state"] = "raw /secret/path"
    payload["review"]["items"][1]["recovery_condition"] = "raw /secret/path"
    payload["review"]["items"][1]["task_id"] = 10**30
    payload["review"]["exclusive_bytes"] = 10**30
    payload["review"]["categories"] = {"metadata_missing": 3, "raw": 1}
    payload["sources"]["review"] = {
        "status": "partial",
        "as_of": int(time.time()),
        "age_seconds": 0,
        "reason": "truncated",
    }
    _write(settings, payload)
    body = client.get("/api/runtime-summary").json()
    assert body["status"] == "stale"
    assert body["data"]["review"]["exclusive_bytes"] is None
    assert body["data"]["review"]["physical_status"] == "unknown"
    assert body["data"]["review"]["categories"] == {"metadata_missing": 3}
    assert body["data"]["review"]["items"][0]["category"] == "unknown"
    assert body["data"]["review"]["items"][0]["logical_bytes"] is None
    assert body["data"]["review"]["items"][0]["task_chain_state"] == "none"
    assert body["data"]["review"]["items"][0]["recovery_condition"] == "insufficient-evidence"
    assert body["data"]["review"]["items"][0]["task_id"] is None
    dumped = json.dumps(body)
    assert "../../private" not in dumped
    assert "raw /secret/path" not in dumped
    assert "部分数据源" in (body["message"] or "")
