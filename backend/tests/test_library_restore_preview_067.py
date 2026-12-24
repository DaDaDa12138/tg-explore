"""067: restore preview offload, explicit lease ownership and egress budget."""
from __future__ import annotations

import asyncio
import json
import os
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.api.routes_library import _PreviewBytesResponse
from app.library import restore_preview
from app.library.restore_preview import (
    MaterialIdentity,
    _preview_admission,
    _run_preview_cpu,
    preview_manifest_response,
    shutdown_preview_workers,
    start_preview_workers,
)
from pydantic import ValidationError

MiB = 1024 * 1024


def _settings(**overrides):
    base = dict(
        restore_preview_cpu_concurrency=1,
        restore_preview_cpu_timeout=5.0,
        restore_preview_cpu_waiters=0,
        restore_preview_admission_concurrency=1,
        restore_preview_admission_waiters=0,
        restore_preview_admission_reserve_bytes=8 * MiB,
        restore_preview_admission_max_bytes=16 * MiB,
        restore_preview_admission_timeout=0.5,
        restore_preview_total_timeout=60.0,
        restore_preview_egress_timeout=30.0,
        restore_manifest_engine="python",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _report(**overrides):
    report = {
        "report_version": 1,
        "generated_at": "2026-12-24T00:00:00Z",
        "result": "clean",
        "library": {
            "id": 4,
            "name": "restore",
            "account_id": 1,
            "channel_id": 7001,
        },
        "material": {
            "source": "ledger",
            "source_label": "ledger",
            "generation_id": 1,
            "job_id": 42,
            "generation": 1,
            "uuid": "60000000-0000-4000-8000-000000000001",
            "sha256": "a" * 64,
            "size": 2,
            "state": "sent",
            "source_hash": "f" * 64,
            "has_payload": True,
            "receipt_complete": True,
            "is_current_pointer": True,
            "preview_ready": True,
            "checksum_state": "verified",
            "label": "restore",
            "note": "",
            "filename": "restore.json",
            "receipt": {"state": "sent", "complete": True},
        },
        "verification": {
            "checksum": "sha256",
            "bytes_verified": True,
            "hash_state": "verified",
            "size_ok": True,
            "sha256_ok": True,
            "recorded_size": 2,
            "recorded_sha256": "a" * 64,
            "encoding": "utf-8",
            "scope": {},
            "scope_ok": True,
            "raw_entries": 1,
            "raw_parts": 1,
            "parsed_files": 1,
            "tombstones": 0,
            "duplicate_entries": 0,
            "invalid_entries": 0,
            "parser_errors_total": 0,
            "counts_consistent": True,
        },
        "summary": {"entries": 1},
        "items": [],
        "invalid_items": [],
        "parser_errors": [],
        "parser_errors_truncated": 0,
        "duplicate_paths": [],
        "limitations": [],
    }
    report.update(overrides)
    return report


def _scope():
    return {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": "/",
        "raw_path": b"/",
        "query_string": b"",
        "root_path": "",
        "headers": [],
        "client": ("127.0.0.1", 12345),
        "server": ("test", 80),
    }


async def _receive():
    return {"type": "http.request", "body": b"", "more_body": False}


async def _wait_until(predicate, timeout=2.0):
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


@pytest.mark.asyncio
async def test_preview_manifest_response_validates_and_serializes_in_worker(monkeypatch):
    monkeypatch.setattr(restore_preview, "get_settings", lambda: _settings())
    report = _report()
    report["material"]["job_id"] = 2**63 - 1
    report["material"]["generation"] = 2**63 - 2
    report["material"]["size"] = 2**62
    report["verification"]["computed_size"] = 2**62 + 1

    async def fake_admitted(*args, **kwargs):
        return report

    monkeypatch.setattr(restore_preview, "_preview_manifest_admitted", fake_admitted)
    original = restore_preview._validate_and_serialize_preview_report
    worker_threads = []

    def tracked(value):
        worker_threads.append(threading.get_ident())
        return original(value)

    monkeypatch.setattr(
        restore_preview, "_validate_and_serialize_preview_report", tracked
    )
    raw, lease = await preview_manifest_response(object(), 4, MaterialIdentity())
    assert worker_threads and worker_threads[0] != threading.get_ident()
    payload = json.loads(raw)
    assert payload["material"]["job_id"] == 2**63 - 1
    assert payload["material"]["generation"] == 2**63 - 2
    assert payload["verification"]["computed_size"] == 2**62 + 1
    assert b'"job_id":9223372036854775807' in raw
    # Compact JSON: no indentation spaces after separators.
    assert b'": ' not in raw
    state = restore_preview._admission_state(asyncio.get_running_loop())
    assert state.active == 1
    assert state.reserved == 8 * MiB
    lease.release_hold_from_any_thread()
    lease.release_hold_from_any_thread()
    assert await _wait_until(lambda: state.active == 0 and state.reserved == 0)


@pytest.mark.asyncio
async def test_preview_manifest_response_validation_failure_releases_lease(monkeypatch):
    monkeypatch.setattr(restore_preview, "get_settings", lambda: _settings())
    report = _report(summary="not-an-object")

    async def fake_admitted(*args, **kwargs):
        return report

    monkeypatch.setattr(restore_preview, "_preview_manifest_admitted", fake_admitted)
    with pytest.raises(ValidationError):
        await preview_manifest_response(object(), 4, MaterialIdentity())
    state = restore_preview._admission_state(asyncio.get_running_loop())
    assert state.active == 0
    assert state.reserved == 0


@pytest.mark.asyncio
async def test_preview_bytes_response_releases_lease_on_send_exception_and_timeout():
    async with _preview_admission() as lease:
        lease.add_hold()
        response = _PreviewBytesResponse(
            b'{"ok":true}',
            lease,
            filename="restore-report.json",
            egress_timeout=0.05,
        )
        assert response.headers["cache-control"] == "private, no-store"
        assert response.headers["x-content-type-options"] == "nosniff"
        assert response.headers["content-disposition"] == (
            'attachment; filename="restore-report.json"'
        )

        async def failing_send(message):
            if message["type"] == "http.response.body":
                raise RuntimeError("client gone")

        with pytest.raises(RuntimeError):
            await response(_scope(), _receive, failing_send)

    async with _preview_admission() as lease:
        lease.add_hold()
        response = _PreviewBytesResponse(b"{}", lease, egress_timeout=0.05)

        async def slow_send(message):
            if message["type"] == "http.response.body":
                await asyncio.Event().wait()

        with pytest.raises(TimeoutError):
            await response(_scope(), _receive, slow_send)

    state = restore_preview._admission_state(asyncio.get_running_loop())
    assert await _wait_until(lambda: state.active == 0 and state.reserved == 0)


@pytest.fixture(autouse=True)
def _preview_lifecycle():
    start_preview_workers()
    yield
    shutdown_preview_workers()


@pytest.mark.asyncio
async def test_shutdown_refuses_registration_until_explicit_lifecycle_restart(monkeypatch):
    monkeypatch.setattr(restore_preview, "get_settings", lambda: _settings())
    threads = []

    def work():
        threads.append(threading.get_ident())
        return "ok"

    async def one():
        async with _preview_admission() as lease:
            return await _run_preview_cpu(work, lease=lease)

    assert await one() == "ok"
    shutdown_preview_workers()
    assert restore_preview._PREVIEW_POOLS == {}
    with pytest.raises(restore_preview.RestorePreviewError) as exc:
        await one()
    assert exc.value.status_code == 503
    start_preview_workers()
    assert await one() == "ok"
    assert len(threads) == 2
    shutdown_preview_workers()
    assert restore_preview._PREVIEW_POOLS == {}


@pytest.mark.asyncio
async def test_shutdown_while_worker_runs_rebuilds_pool_and_rejects_closing(monkeypatch):
    monkeypatch.setattr(
        restore_preview,
        "get_settings",
        lambda: _settings(restore_preview_admission_concurrency=2),
    )
    started = threading.Event()
    release = threading.Event()

    def blocking():
        started.set()
        release.wait(5)
        return "old"

    async def old_work():
        async with _preview_admission() as lease:
            return await _run_preview_cpu(blocking, lease=lease)

    old_pool = restore_preview._preview_pool(1)
    task = asyncio.create_task(old_work())
    assert await asyncio.to_thread(started.wait, 2)
    # Shutdown clears the map while the old worker is still running; it must
    # not be able to accept a new registration through the closing pool.
    shutdown_preview_workers()
    assert restore_preview._PREVIEW_POOLS == {}
    assert old_pool.closing

    def quick():
        return "new"

    async def new_work():
        async with _preview_admission() as lease:
            return await _run_preview_cpu(quick, lease=lease)

    with pytest.raises(restore_preview.RestorePreviewError) as exc:
        await new_work()
    assert exc.value.status_code == 503
    assert restore_preview._PREVIEW_POOLS == {}
    assert old_pool in restore_preview._PREVIEW_DRAINING

    release.set()
    assert await task == "old"
    assert await asyncio.to_thread(
        lambda: old_pool not in restore_preview._PREVIEW_DRAINING
    )
    start_preview_workers()
    assert await new_work() == "new"
    assert restore_preview._PREVIEW_POOLS
    assert restore_preview._PREVIEW_POOLS[1] is not old_pool

    monkeypatch.setattr(restore_preview, "_preview_pool", lambda workers: old_pool)
    with pytest.raises(restore_preview.RestorePreviewError) as exc:
        restore_preview._submit_preview_cpu(quick, workers=1, waiters=0)
    assert exc.value.status_code == 503

    shutdown_preview_workers()
    assert restore_preview._PREVIEW_POOLS == {}


@pytest.mark.asyncio
async def test_preview_response_peak_rss_under_budget(monkeypatch):
    monkeypatch.setattr(restore_preview, "get_settings", lambda: _settings())
    report = _report(limitations=["x" * (8 * MiB)])
    report["summary"]["entries"] = 1

    async def fake_admitted(*args, **kwargs):
        return report

    monkeypatch.setattr(restore_preview, "_preview_manifest_admitted", fake_admitted)

    def _status():
        values = {}
        for line in Path("/proc/self/status").read_text().splitlines():
            if line.startswith(("VmRSS:", "VmHWM:")):
                key, value = line.split(":", 1)
                values[key] = int(value.strip().split()[0]) * 1024
        return values

    before = _status()
    raw, lease = await preview_manifest_response(object(), 4, MaterialIdentity())
    after = _status()
    lease.release_hold_from_any_thread()
    assert len(raw) > 8 * MiB
    peak_delta = max(0, after["VmHWM"] - before["VmHWM"])
    assert peak_delta < 320 * MiB
    out = os.environ.get("TGCOPY_PREVIEW_METRICS_OUT")
    if out:
        payload = {
            "case": "preview_manifest_response_8MiB",
            "input_bytes": len(raw),
            "budget_bytes": 320 * MiB,
            "rss_before_bytes": before["VmRSS"],
            "rss_after_bytes": after["VmRSS"],
            "hwm_before_bytes": before["VmHWM"],
            "hwm_after_bytes": after["VmHWM"],
            "peak_delta_bytes": peak_delta,
        }
        Path(out).parent.mkdir(parents=True, exist_ok=True)
        Path(out).write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
