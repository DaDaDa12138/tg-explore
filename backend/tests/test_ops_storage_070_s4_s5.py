"""Iteration 070 S4/S5: combined disk ledger, pending approval list, cache telemetry."""

from __future__ import annotations

import asyncio
import errno
import json
import os
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from app.config import Settings
from app.library.cache import ChunkCache, status_error_code

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ops"))
import storage_ledger  # noqa: E402
import storage_maintenance as sm  # noqa: E402
from test_ops_storage_maintenance import (  # noqa: F401
    _material_env,
    _policy,
    _run,
)


# --------------------------------------------------------------------------
# S4: ledger categories, cross-item dedupe, combined budget
# --------------------------------------------------------------------------


def test_ledger_categories_combined_total_and_cross_item_hardlink_dedupe(tmp_path):
    state = tmp_path / "state"
    state.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    backups = tmp_path / "backups"
    backups.mkdir()
    (state / "storage-status.json").write_bytes(b"s" * 10)
    (backups / "b.db").write_bytes(b"b" * 20)
    for name in ("cache", "thumbs", "rss", "library", "mystery"):
        (data / name).mkdir()
    (data / "cache" / "chunk.bin").write_bytes(b"c" * 100)
    (data / "thumbs" / "t.jpg").write_bytes(b"t" * 50)
    (data / "rss" / "obj.bin").write_bytes(b"r" * 80)
    (data / "library" / "meta.json").write_bytes(b"m" * 20)
    (data / "mystery" / "x.bin").write_bytes(b"x" * 30)
    (data / "tgcopy.db").write_bytes(b"d" * 10)
    (data / "secret.key").write_bytes(b"k" * 1)
    (data / "legacy.db").write_bytes(b"l" * 5)
    # Same inode reachable from two categories: counted once (cache is scanned first).
    os.link(data / "rss" / "obj.bin", data / "cache" / "shared.bin")

    ledger = storage_ledger.collect_ledger(
        state_dir=state,
        data_dir=data,
        backup_dir=backups,
        now=datetime.now(timezone.utc),
        budget_bytes=10_000,
    )
    cats = ledger["categories"]
    assert set(cats) == {
        "managed",
        "rebuildable",
        "persistent",
        "business",
        "unknown",
    }
    total = sum(c["logical_bytes"] for c in cats.values())
    # 10 + 20 + 100 + 80(shared) + 50 + 20 + 30 + 10 + 1 + 5 = 326
    assert ledger["known_total_bytes"] == total == 326
    assert ledger["known_total_allocated_bytes"] == sum(
        c["allocated_bytes"] for c in cats.values()
    )
    assert cats["business"]["logical_bytes"] == 0  # hardlink already counted under cache
    assert cats["business"]["files"] == 1
    assert cats["persistent"]["logical_bytes"] == 31  # library 20 + db 10 + secret 1
    assert cats["rebuildable"]["logical_bytes"] == 230  # cache 180 + thumbs 50
    assert cats["unknown"]["logical_bytes"] == 35  # mystery dir 30 + legacy.db 5
    assert ledger["unknown_bytes"] == 35
    assert ledger["business_bytes"] == 0
    assert ledger["persistent_bytes"] == 31
    assert ledger["rebuildable_bytes"] == 230
    assert ledger["over_budget"] is False
    assert ledger["complete"] is True
    assert ledger["reclaimable_bytes"] is None
    assert ledger["business_media"]["measured"] is False

    small = storage_ledger.collect_ledger(
        state_dir=state,
        data_dir=data,
        backup_dir=backups,
        now=datetime.now(timezone.utc),
        budget_bytes=100,
    )
    assert small["known_total_bytes"] == 326
    assert small["over_budget"] is True


def test_status_budget_combines_files_images_and_container_logs(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    log = tmp_path / "container.log"
    log.write_bytes(b"L" * 1000)
    docker.log_path = str(log)
    policy = _policy(
        images_keep=2,
        managed_overhead_soft_bytes=10,
        backup_soft_bytes=10,
        backup_min_restore_sets=0,
    )
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=policy)
    assert result["ok"] is True
    status = json.loads((compose.parent / "state" / "storage-status.json").read_text())
    managed = status["managed"]
    comp = managed["components"]
    ledger = managed["ledger"]
    assert comp["image_estimate_bytes"] == managed["images"]["unique_bytes"] > 0
    assert comp["container_log_bytes"] == 1000
    assert comp["files_bytes"] == ledger["files_bytes"]
    assert (
        managed["total_bytes"]
        == managed["known_total_bytes"]
        == ledger["known_total_bytes"]
        == comp["files_bytes"] + comp["image_estimate_bytes"] + comp["container_log_bytes"]
    )
    assert managed["total_bytes"] > comp["files_bytes"]
    assert ledger["over_budget"] is True
    assert "managed_overhead_over_budget" in status["reasons"]
    assert status["managed"]["cache"]["telemetry"]["ready"] is True
    assert result["cache_telemetry"]["ok"] is True
    assert (data_dir / "runtime" / "telemetry").is_dir()


def test_pending_confirmation_lists_bounded_concrete_manual_items(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    old_root = compose.parent / "backups"
    old_root.mkdir()
    (old_root / "legacy-old.db").write_bytes(b"o" * 4096)
    result = _run(
        docker,
        db,
        data_dir,
        backup_dir,
        compose,
        apply=False,
        policy=_policy(backup_min_restore_sets=0),
    )
    status = result["status"]
    inv = status["pending_confirmation"]["inventory"]
    assert inv["read_only"] is True
    assert inv["items"], "pending approval list must expose concrete items"
    assert inv["total_items"] >= len(inv["items"])
    assert inv["truncated"] == (inv["total_items"] > len(inv["items"]))
    for item in inv["items"]:
        assert not item["relative_path"].startswith("/")
        assert item["root"] in ("old", "managed", "app", "logs")
        assert item["classification"] in ("manual_pending", "unknown")
        assert item["reclaim_estimate_bytes"] >= 0
    legacy = next(
        item for item in inv["items"] if item["relative_path"].endswith("legacy-old.db")
    )
    assert legacy["classification"] == "manual_pending"
    assert legacy["reclaim_estimate_bytes"] == 4096
    assert legacy["reversible"] is False
    assert inv["pending_reclaim_estimate_bytes"] >= 4096
    assert inv["pending_reclaim_estimate_complete"] is True
    assert "legacy-old.db" in json.dumps(inv)


def test_cache_status_prefers_telemetry_and_reports_publish_state(tmp_path):
    data = tmp_path / "data"
    (data / "runtime").mkdir(parents=True)
    now = datetime.now(timezone.utc)
    payload = {
        "schema": sm.CACHE_STATUS_SCHEMA,
        "generated_at": now.isoformat(),
        "mode": "enforce",
        "high_watermark_bytes": 100,
        "low_watermark_bytes": 50,
        "bytes": 1,
        "chunks": 1,
        "active_leases": 0,
        "pinned_bytes": 0,
        "ttl_seconds": 60,
        "evictions": 0,
        "evictions_bytes": 0,
        "bypasses": 0,
        "bypass_reasons": {},
        "last_action": "none",
        "skip_reason": "",
    }
    legacy = data / "runtime" / "library-cache-status.json"
    legacy.write_text(json.dumps(payload))
    got = sm._read_cache_governance(data, now)
    assert got is not None
    assert got["source"] == "legacy" and got["fresh"] is True
    assert got["status_publish"] is None

    telemetry = data / "runtime" / "telemetry"
    telemetry.mkdir()
    tel_path = telemetry / "library-cache-status.json"
    payload["publish"] = {
        "ok": False,
        "generation": 0,
        "last_attempt_at": now.isoformat(),
        "last_success_at": None,
        "last_error_code": "permission_denied",
        "last_error_at": now.isoformat(),
        "failures": 3,
    }
    tel_path.write_text(json.dumps(payload))
    got = sm._read_cache_governance(data, now)
    assert got is not None
    assert got["source"] == "telemetry"
    assert got["fresh"] is False
    assert got["status_publish"]["ok"] is False
    assert got["status_publish"]["last_error_code"] == "permission_denied"
    assert got["status_publish"]["failures"] == 3

    payload["publish"].update(
        {"ok": True, "generation": 1, "last_success_at": now.isoformat(), "failures": 0}
    )
    tel_path.write_text(json.dumps(payload))
    assert sm._read_cache_governance(data, now)["fresh"] is True

    stale = now - timedelta(hours=1)
    payload["generated_at"] = stale.isoformat()
    tel_path.write_text(json.dumps(payload))
    got = sm._read_cache_governance(data, now)
    assert got["stale"] is True and got["fresh"] is False


def test_ensure_cache_telemetry_dir_is_idempotent_and_never_touches_runtime(tmp_path):
    data = tmp_path / "data"
    runtime = data / "runtime"
    runtime.mkdir(parents=True)
    runtime.chmod(0o750)
    before = runtime.stat()
    result = sm.ensure_cache_telemetry_dir(data)
    assert result["ok"] is True and result["created"] is True
    telemetry = runtime / "telemetry"
    assert telemetry.is_dir()
    assert (telemetry.stat().st_mode & 0o777) == 0o750
    after = runtime.stat()
    assert (after.st_mode & 0o777) == 0o750
    assert after.st_uid == before.st_uid and after.st_gid == before.st_gid
    state = sm._telemetry_dir_state(data)
    assert state["present"] and state["ready"] and state["owned_by_data_owner"]
    again = sm.ensure_cache_telemetry_dir(data)
    assert again["ok"] is True and again["created"] is False
    assert sm.cache_telemetry_dir(data) == telemetry


def test_status_flags_telemetry_not_ready_and_publish_failure(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    now = datetime.now(timezone.utc)
    payload = {
        "schema": sm.CACHE_STATUS_SCHEMA,
        "generated_at": now.isoformat(),
        "mode": "enforce",
        "bytes": 1,
        "chunks": 1,
        "active_leases": 0,
        "pinned_bytes": 0,
        "ttl_seconds": 60,
        "bypasses": 0,
        "bypass_reasons": {},
        "last_action": "none",
        "skip_reason": "",
        "publish": {
            "ok": False,
            "generation": 0,
            "last_attempt_at": now.isoformat(),
            "last_success_at": None,
            "last_error_code": "permission_denied",
            "last_error_at": now.isoformat(),
            "failures": 2,
        },
    }
    (runtime / "library-cache-status.json").write_text(json.dumps(payload))
    result = _run(
        docker, db, data_dir, backup_dir, compose, apply=False, policy=_policy(backup_min_restore_sets=0)
    )
    status = result["status"]
    assert status["managed"]["cache"]["telemetry"]["ready"] is False
    assert status["managed"]["cache"]["telemetry"]["reason"] == "missing"
    assert status["managed"]["cache"]["status_source"] == "legacy"
    assert status["managed"]["cache"]["status_publish"]["ok"] is False
    assert "cache_telemetry_not_ready" in status["reasons"]
    assert "cache_status_publish_failed" in status["reasons"]


def test_config_default_cache_status_path_is_telemetry_dir(tmp_path):
    settings = Settings(data_dir=tmp_path, secret_key="unit-test-secret")
    assert settings.library_cache_status_file == (
        tmp_path / "runtime" / "telemetry" / "library-cache-status.json"
    )


# --------------------------------------------------------------------------
# S5: non-silent publish, heartbeat, cancellation safety
# --------------------------------------------------------------------------


def test_status_error_code_mapping():
    assert status_error_code(PermissionError(errno.EACCES, "no")) == "permission_denied"
    assert status_error_code(OSError(errno.ENOTDIR, "no")) == "not_dir"
    assert status_error_code(OSError(errno.ENOSPC, "no")) == "no_space"
    assert status_error_code(OSError(errno.EROFS, "no")) == "read_only"
    assert status_error_code(OSError(errno.EIO, "no")) == "io_error"


def test_cache_write_status_records_failure_and_recovers(tmp_path):
    blocker = tmp_path / "blocked"
    blocker.write_text("not a directory")
    status_path = blocker / "library-cache-status.json"
    cache = ChunkCache(
        tmp_path / "cache",
        max_bytes=1024,
        chunk_bytes=64,
        min_free_bytes=0,
        guard_reserve_bytes=0,
        mode="enforce",
        high_watermark_bytes=1024,
        status_path=status_path,
    )
    assert cache.write_status() is False
    cache._last_status_at = time.monotonic()
    state = cache.stats()["status_publish"]
    assert state["ok"] is False
    assert state["generation"] == 0
    assert state["failures"] == 1
    assert state["last_error_code"] in ("io_error", "not_dir")
    assert state["last_success_at"] is None

    blocker.unlink()
    status_path.parent.mkdir()
    assert cache.write_status() is True
    payload = json.loads(status_path.read_text())
    assert payload["publish"]["ok"] is True
    assert payload["publish"]["generation"] == 1
    assert payload["publish"]["failures"] == 0
    assert payload["pid"] == os.getpid()
    assert "published_at" in payload
    state = cache.stats()["status_publish"]
    assert state["ok"] is True and state["failures"] == 0
    assert state["last_success_at"] is not None


@pytest.mark.asyncio
async def test_cache_heartbeat_publishes_without_requests(tmp_path):
    status_path = tmp_path / "runtime" / "telemetry" / "library-cache-status.json"
    cache = ChunkCache(
        tmp_path / "cache",
        max_bytes=1024,
        chunk_bytes=64,
        min_free_bytes=0,
        guard_reserve_bytes=0,
        mode="enforce",
        high_watermark_bytes=1024,
        status_path=status_path,
    )
    cache.start_status_publisher(heartbeat_seconds=0.5)
    try:
        for _ in range(40):
            if status_path.exists():
                break
            await asyncio.sleep(0.05)
        assert status_path.exists()
        first = json.loads(status_path.read_text())
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            payload = json.loads(status_path.read_text())
            if payload["publish"]["generation"] >= 2:
                break
            await asyncio.sleep(0.05)
        assert payload["publish"]["generation"] >= 2
        assert payload["publish"]["ok"] is True
        assert payload["schema"] == "tgcopy-cache-governance-1"
        assert first["publish"]["ok"] is True
    finally:
        cache.stop_status_publisher()


@pytest.mark.asyncio
async def test_cache_cancellation_waits_for_worker_thread_before_releasing_lock(tmp_path):
    cache = ChunkCache(
        tmp_path / "cache",
        max_bytes=1024,
        chunk_bytes=64,
        min_free_bytes=0,
        guard_reserve_bytes=0,
        mode="enforce",
        high_watermark_bytes=1024,
    )
    started = threading.Event()
    finished = threading.Event()
    original_store = cache._store

    def slow_store(path, data):
        started.set()
        time.sleep(0.4)
        original_store(path, data)
        finished.set()

    cache._store = slow_store
    data = b"z" * 64

    async def loader():
        return data

    task = asyncio.create_task(
        cache.get(library_id=1, sha256="a" * 64, part_idx=0, chunk_idx=0, loader=loader, expected=64)
    )
    assert await asyncio.to_thread(started.wait, 3.0)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert finished.is_set(), "cancellation must not propagate before the worker thread ends"
    assert not cache._budget_lock.locked()
    path = cache.path_for(library_id=1, sha256="a" * 64, part_idx=0, chunk_idx=0)
    assert path.exists()

    # The cache must still be usable afterwards.
    async def loader2():
        return b"y" * 64

    out = await cache.get(
        library_id=1, sha256="a" * 64, part_idx=0, chunk_idx=1, loader=loader2, expected=64
    )
    assert out == b"y" * 64

def test_deploy_creates_app_owned_telemetry_dir(tmp_path, monkeypatch):
    import deploy_app
    from test_ops_deploy_app import (
        _deploy_run_switching_container,
        _integration_fixture,
        _permissive_policy,
    )

    db, data_dir, runtime, compose, docker = _integration_fixture(tmp_path)
    calls: list[list[str]] = []
    monkeypatch.setattr(
        deploy_app, "_run", _deploy_run_switching_container(calls, docker, images="tg-copy:new")
    )
    monkeypatch.setattr(deploy_app, "_RunDocker", lambda *, dry_run: docker)
    result = deploy_app.deploy(
        compose=compose,
        db=db,
        backup_dir=data_dir / "backups",
        image="tg-copy:new",
        service="tg-copy",
        expected_revision="0010",
        policy_path=_permissive_policy(tmp_path),
    )
    assert result["cache_telemetry"]["ok"] is True
    telemetry = runtime / "telemetry"
    assert telemetry.is_dir()
    assert (telemetry.stat().st_mode & 0o777) == 0o750
    assert result["maintenance"]["status"] == "normal"
