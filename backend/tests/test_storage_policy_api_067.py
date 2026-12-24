"""067: read-only storage policy endpoint and snapshot trust boundaries."""
from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

from app.obs import storage_status


def _iso(delta_seconds: int = 0) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=delta_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")


def _snapshot(**overrides):
    doc = {
        "schema": "tgcopy-storage-status-1",
        "policy_version": "storage-policy-067",
        "generated_at": _iso(),
        "status": "normal",
        "complete": True,
        "partial_reasons": [],
        "reasons": [],
        "thresholds": {
            "host_free_warn_bytes": 12 * 1024**3,
            "host_free_hard_bytes": 8 * 1024**3,
            "managed_overhead_soft_bytes": 5 * 1024**3,
            "backup_soft_bytes": 1024**3,
            "cache_soft_bytes": 2 * 1024**3,
            "images_keep": 2,
            "backup_keep": 3,
            "backup_min_restore_sets": 2,
        },
        "filesystem": {
            "total_bytes": 100 * 1024**3,
            "free_bytes": 40 * 1024**3,
            "used_bytes": 60 * 1024**3,
            "free_percent": 40.0,
            "inodes_total": 1000,
            "inodes_free": 500,
        },
        "managed": {
            "total_bytes": 3 * 1024**3,
            "images": {
                "available": True,
                "count": 2,
                "target": 2,
                "unique_bytes": 334 * 1024**2,
                "virtual_bytes": 570 * 1024**2,
                "protected_count": 2,
                "unknown_identity_count": 0,
                "containers": 1,
            },
            "backups": {
                "verified_sets": 3,
                "deployment_sets": 2,
                "pending_sets": 0,
                "failed_sets": 0,
                "invalid_sets": 0,
                "legacy_sets": 4,
                "legacy_bytes": 370 * 1024**2,
                "managed_bytes": 290 * 1024**2,
                "total_bytes": 660 * 1024**2,
                "budget_bytes": 1024**3,
                "keep": 3,
                "min_restore_sets": 2,
            },
            "cache": {"bytes": 1900 * 1024**2, "budget_bytes": 2 * 1024**3, "managed_by_app": True},
            "logs": {
                "container_bytes": 7 * 1024**2,
                "app_bytes": 28 * 1024**2,
                "total_bytes": 35 * 1024**2,
                "driver": "json-file",
                "max_size": "10m",
                "max_file": "3",
                "compliant": True,
            },
            "staging": {"bytes": 0, "files": 0},
            "audit": {"bytes": 1024},
        },
        "persistent": {
            "database_bytes": 97 * 1024**2,
            "wal_bytes": 4 * 1024**2,
            "shm_bytes": 32 * 1024,
            "total_bytes": 101 * 1024**2,
            "secret_key_present": True,
            "secret_key_mode": "0600",
            "media_measured": False,
        },
        "pending_confirmation": {
            "legacy_backup_sets": 4,
            "legacy_backup_bytes": 370 * 1024**2,
            "reason": "legacy_backups_without_manifest",
        },
        "last_run": {
            "at": _iso(-3600),
            "mode": "daily",
            "applied": True,
            "status": "normal",
            "reclaimed_bytes": 1024,
            "removed_images": 0,
            "removed_backup_sets": 0,
            "created_backup_sets": 0,
            "removed_temp_files": 0,
        },
    }
    doc.update(overrides)
    return doc


def _write(settings, doc) -> None:
    runtime = settings.data_dir / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "storage-status.json").write_text(json.dumps(doc), encoding="utf-8")


def test_storage_policy_requires_authentication(client):
    assert client.get("/api/system/storage-policy").status_code == 401


def test_no_report_is_explicit(client, admin):
    body = client.get("/api/system/storage-policy").json()
    assert body["state"] == "no_report"
    assert body["snapshot"] is None
    assert body["stale_after_seconds"] == storage_status.STALE_AFTER_SECONDS
    assert "尚无" in body["message"]


def test_valid_snapshot_is_whitelisted_and_reports_budget_state(client, admin, settings):
    doc = _snapshot()
    doc["paths"] = ["/opt/tg-copy/data/secret.key"]
    doc["image_id"] = "sha256:should-not-leak"
    _write(settings, doc)
    body = client.get("/api/system/storage-policy").json()
    assert body["state"] == "normal"
    assert body["snapshot"]["managed"]["images"]["count"] == 2
    assert body["snapshot"]["managed"]["backups"]["verified_sets"] == 3
    assert body["snapshot"]["managed"]["cache"]["bytes"] == 1900 * 1024**2
    assert body["snapshot"]["pending_confirmation"]["legacy_backup_sets"] == 4
    assert body["snapshot"]["last_run"]["reclaimed_bytes"] == 1024
    text = json.dumps(body)
    assert "should-not-leak" not in text
    assert "/opt/tg-copy" not in text
    assert "paths" not in text


def test_warn_and_blocked_states_pass_through(client, admin, settings):
    _write(settings, _snapshot(status="warn", reasons=["cache_over_budget"]))
    body = client.get("/api/system/storage-policy").json()
    assert body["state"] == "warn"
    assert body["reasons"] == ["cache_over_budget"]
    _write(settings, _snapshot(status="blocked", reasons=["host_free_below_hard"]))
    body = client.get("/api/system/storage-policy").json()
    assert body["state"] == "blocked"


def test_stale_snapshot_keeps_last_values_but_is_not_normal(client, admin, settings):
    _write(settings, _snapshot(generated_at=_iso(-27 * 3600)))
    body = client.get("/api/system/storage-policy").json()
    assert body["state"] == "stale"
    assert body["snapshot"] is not None
    assert body["age_seconds"] > body["stale_after_seconds"]
    assert "过期" in body["message"]


def test_future_timestamp_is_clock_skew_stale(client, admin, settings):
    _write(settings, _snapshot(generated_at=_iso(3600)))
    body = client.get("/api/system/storage-policy").json()
    assert body["state"] == "stale"
    assert "时钟" in body["message"]


def test_oversize_and_invalid_schema_are_rejected(client, admin, settings):
    runtime = settings.data_dir / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    (runtime / "storage-status.json").write_bytes(b"{" + b" " * (storage_status.MAX_BYTES + 10) + b"}")
    assert client.get("/api/system/storage-policy").json()["state"] == "invalid"
    _write(settings, _snapshot(schema="other-schema"))
    body = client.get("/api/system/storage-policy").json()
    assert body["state"] == "invalid"
    assert body["snapshot"] is None


def test_malformed_payload_is_invalid_not_partial(client, admin, settings):
    doc = _snapshot()
    doc["managed"]["images"]["count"] = "not-a-number"
    _write(settings, doc)
    body = client.get("/api/system/storage-policy").json()
    assert body["state"] == "invalid"
    assert body["snapshot"] is None
    assert "不符合" in body["message"]


def test_symlink_snapshot_is_rejected(client, admin, settings, tmp_path):
    runtime = settings.data_dir / "runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    target = tmp_path / "elsewhere.json"
    target.write_text(json.dumps(_snapshot()), encoding="utf-8")
    os.symlink(target, runtime / "storage-status.json")
    assert client.get("/api/system/storage-policy").json()["state"] == "invalid"


def test_permission_error_is_reported(client, admin, settings, monkeypatch):
    _write(settings, _snapshot())
    real_open = os.open

    def deny(path, flags, *args, **kwargs):
        if str(path).endswith("storage-status.json"):
            raise PermissionError(13, "denied")
        return real_open(path, flags, *args, **kwargs)

    monkeypatch.setattr(os, "open", deny)
    body = client.get("/api/system/storage-policy").json()
    assert body["state"] == "permission"
    assert body["snapshot"] is None


def test_unknown_logs_and_legacy_integer_max_file_are_accepted(client, admin, settings):
    """Unknown log facts stay null; a v0.1.52 int max_file still validates."""
    doc = _snapshot()
    doc["managed"]["logs"].update(
        {"driver": None, "max_size": None, "max_file": None, "compliant": None}
    )
    doc["partial_reasons"] = ["container_log_unknown"]
    _write(settings, doc)
    body = client.get("/api/system/storage-policy").json()
    assert body["state"] == "normal"
    assert body["snapshot"]["managed"]["logs"]["driver"] is None
    assert body["snapshot"]["managed"]["logs"]["max_file"] is None

    doc = _snapshot()
    doc["managed"]["logs"]["max_file"] = 3
    _write(settings, doc)
    body = client.get("/api/system/storage-policy").json()
    assert body["state"] == "normal"
    assert body["snapshot"]["managed"]["logs"]["max_file"] == "3"
