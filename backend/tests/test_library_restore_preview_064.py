"""064: preview CPU work must not block the event loop and must be bounded."""
from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

import pytest
from app.library import restore_preview
from app.library.restore_preview import RestorePreviewError, _run_preview_cpu


def _settings(*, concurrency: int, timeout: float):
    return SimpleNamespace(
        restore_preview_cpu_concurrency=concurrency,
        restore_preview_cpu_timeout=timeout,
    )


@pytest.fixture(autouse=True)
def _preview_lifecycle():
    restore_preview.start_preview_workers()
    yield
    restore_preview.shutdown_preview_workers()


@pytest.mark.asyncio
async def test_preview_cpu_worker_keeps_the_event_loop_responsive(monkeypatch):
    monkeypatch.setattr(
        restore_preview, "get_settings", lambda: _settings(concurrency=1, timeout=5.0)
    )
    release = threading.Event()
    entered = threading.Event()

    def work():
        entered.set()
        release.wait(timeout=2)
        return "done"

    task = asyncio.create_task(_run_preview_cpu(work))
    await asyncio.sleep(0.02)
    assert entered.is_set()
    ticks = 0
    for _ in range(5):
        await asyncio.sleep(0.01)
        ticks += 1
    assert ticks == 5
    release.set()
    assert await task == "done"


@pytest.mark.asyncio
async def test_preview_admission_timeout_is_a_stable_503(monkeypatch):
    monkeypatch.setattr(
        restore_preview, "get_settings", lambda: _settings(concurrency=1, timeout=0.05)
    )
    release = threading.Event()
    entered = threading.Event()

    def work():
        entered.set()
        release.wait(timeout=2)
        return "done"

    first = asyncio.create_task(_run_preview_cpu(work))
    await asyncio.sleep(0.02)
    assert entered.is_set()
    with pytest.raises(RestorePreviewError) as raised:
        await _run_preview_cpu(lambda: "second")
    assert raised.value.status_code == 503
    assert raised.value.detail["code"] == "preview_busy"
    release.set()
    assert await first == "done"


@pytest.mark.asyncio
async def test_cancelled_awaiter_keeps_the_real_worker_slot(monkeypatch):
    monkeypatch.setattr(
        restore_preview,
        "get_settings",
        lambda: SimpleNamespace(
            restore_preview_cpu_concurrency=1,
            restore_preview_cpu_timeout=5.0,
            restore_preview_cpu_waiters=0,
        ),
    )
    release = threading.Event()
    entered = threading.Event()

    def work():
        entered.set()
        release.wait(timeout=2)
        return "done"

    first = asyncio.create_task(_run_preview_cpu(work))
    await asyncio.sleep(0.02)
    assert entered.is_set()
    first.cancel()
    with pytest.raises(asyncio.CancelledError):
        await first
    # The HTTP awaiter is gone, but the worker thread still owns the only slot.
    with pytest.raises(RestorePreviewError) as raised:
        await _run_preview_cpu(lambda: "second")
    assert raised.value.status_code == 503
    assert raised.value.retry_after == 5
    release.set()
    await asyncio.sleep(0.1)
    assert await _run_preview_cpu(lambda: "third") == "third"


@pytest.mark.asyncio
async def test_anyio_cancel_keeps_the_real_worker_slot(monkeypatch):
    import anyio

    monkeypatch.setattr(
        restore_preview,
        "get_settings",
        lambda: SimpleNamespace(
            restore_preview_cpu_concurrency=1,
            restore_preview_cpu_timeout=5.0,
            restore_preview_cpu_waiters=0,
        ),
    )
    release = threading.Event()
    entered = threading.Event()

    def work():
        entered.set()
        release.wait(timeout=2)
        return "done"

    with anyio.move_on_after(0.05):
        await _run_preview_cpu(work)
    assert entered.is_set()
    with pytest.raises(RestorePreviewError):
        await _run_preview_cpu(lambda: "second")
    release.set()
    await asyncio.sleep(0.1)
    assert await _run_preview_cpu(lambda: "third") == "third"


@pytest.mark.asyncio
async def test_worker_exception_and_shutdown_do_not_leak_slots(monkeypatch):
    monkeypatch.setattr(
        restore_preview,
        "get_settings",
        lambda: SimpleNamespace(
            restore_preview_cpu_concurrency=1,
            restore_preview_cpu_timeout=5.0,
            restore_preview_cpu_waiters=0,
        ),
    )

    def boom():
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        await _run_preview_cpu(boom)
    assert await _run_preview_cpu(lambda: "after-exception") == "after-exception"
    restore_preview.shutdown_preview_workers()
    with pytest.raises(RestorePreviewError) as raised:
        await _run_preview_cpu(lambda: "after-shutdown")
    assert raised.value.status_code == 503
    restore_preview.start_preview_workers()
    assert await _run_preview_cpu(lambda: "after-restart") == "after-restart"


@pytest.mark.asyncio
async def test_preview_total_deadline_returns_503_and_releases_admission(monkeypatch):
    settings = SimpleNamespace(
        restore_preview_cpu_concurrency=1,
        restore_preview_cpu_timeout=5.0,
        restore_preview_cpu_waiters=8,
        restore_preview_admission_concurrency=1,
        restore_preview_admission_waiters=1,
        restore_preview_admission_max_bytes=8 * 1024 * 1024,
        restore_preview_admission_reserve_bytes=8 * 1024 * 1024,
        restore_preview_admission_timeout=5.0,
        restore_preview_total_timeout=0.05,
    )
    monkeypatch.setattr(restore_preview, "get_settings", lambda: settings)

    async def slow_load_material(session, library_id, identity):
        await asyncio.sleep(1)

    monkeypatch.setattr(restore_preview, "load_material", slow_load_material)
    with pytest.raises(RestorePreviewError) as raised:
        await restore_preview.preview_manifest(object(), 1, restore_preview.MaterialIdentity())
    assert raised.value.status_code == 503
    assert raised.value.detail["code"] == "preview_busy"
    assert raised.value.retry_after == 5
    # The admission reservation must not leak after the deadline cancels the wait.
    async with restore_preview._preview_admission():
        pass


@pytest.mark.asyncio
async def test_preview_admission_blocks_before_material_load(monkeypatch):
    settings = SimpleNamespace(
        restore_preview_cpu_concurrency=1,
        restore_preview_cpu_timeout=5.0,
        restore_preview_cpu_waiters=0,
        restore_preview_admission_concurrency=1,
        restore_preview_admission_waiters=0,
        restore_preview_admission_max_bytes=8 * 1024 * 1024,
        restore_preview_admission_reserve_bytes=8 * 1024 * 1024,
        restore_preview_admission_timeout=0.05,
    )
    monkeypatch.setattr(restore_preview, "get_settings", lambda: settings)
    loaded = []

    async def fake_load_material(session, library_id, identity):
        loaded.append((library_id, identity))

    monkeypatch.setattr(restore_preview, "load_material", fake_load_material)
    async with restore_preview._preview_admission():
        with pytest.raises(RestorePreviewError) as raised:
            await restore_preview.preview_manifest(object(), 1, restore_preview.MaterialIdentity())
    assert raised.value.status_code == 503
    assert raised.value.detail["code"] == "preview_busy"
    assert raised.value.retry_after == 5
    assert loaded == []


def test_material_is_an_immutable_owned_snapshot():
    from dataclasses import FrozenInstanceError, is_dataclass

    assert is_dataclass(restore_preview.Material)
    material = restore_preview.Material(
        source="ledger", generation_id=1, job_id=1, generation=1,
        uuid="u", sha256="s", size=1, state="sent", source_hash="h",
        manifest_created_at=None, created_at=None, job_created_at=None,
        job_status="done", job_kind="restore", has_payload=True,
        receipt_complete=True, is_current_pointer=True, preview_ready=True,
        receipt={}, payload="{}",
    )
    with pytest.raises(FrozenInstanceError):
        material.payload = "x"


@pytest.mark.asyncio
async def test_preview_admission_bounds_waiters_and_releases_on_exit(monkeypatch):
    settings = SimpleNamespace(
        restore_preview_cpu_concurrency=1,
        restore_preview_cpu_timeout=5.0,
        restore_preview_cpu_waiters=8,
        restore_preview_admission_concurrency=1,
        restore_preview_admission_waiters=1,
        restore_preview_admission_max_bytes=16 * 1024 * 1024,
        restore_preview_admission_reserve_bytes=8 * 1024 * 1024,
        restore_preview_admission_timeout=0.5,
    )
    monkeypatch.setattr(restore_preview, "get_settings", lambda: settings)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def holder():
        async with restore_preview._preview_admission():
            entered.set()
            await release.wait()

    first = asyncio.create_task(holder())
    await entered.wait()

    second = asyncio.create_task(holder())
    await asyncio.sleep(0)
    with pytest.raises(RestorePreviewError) as raised:
        async with restore_preview._preview_admission():
            pass
    assert raised.value.status_code == 503
    assert raised.value.detail["code"] == "preview_busy"
    assert raised.value.retry_after == 5

    release.set()
    await first
    await asyncio.wait_for(second, timeout=1)
    async with restore_preview._preview_admission():
        pass


@pytest.mark.asyncio
async def test_preview_admission_wait_deadline_is_bounded(monkeypatch):
    settings = SimpleNamespace(
        restore_preview_cpu_concurrency=1,
        restore_preview_cpu_timeout=5.0,
        restore_preview_cpu_waiters=8,
        restore_preview_admission_concurrency=1,
        restore_preview_admission_waiters=1,
        restore_preview_admission_max_bytes=16 * 1024 * 1024,
        restore_preview_admission_reserve_bytes=8 * 1024 * 1024,
        restore_preview_admission_timeout=0.05,
    )
    monkeypatch.setattr(restore_preview, "get_settings", lambda: settings)
    entered = asyncio.Event()
    release = asyncio.Event()

    async def holder():
        async with restore_preview._preview_admission():
            entered.set()
            await release.wait()

    first = asyncio.create_task(holder())
    await entered.wait()
    with pytest.raises(RestorePreviewError) as raised:
        async with restore_preview._preview_admission():
            pass
    assert raised.value.detail["code"] == "preview_busy"
    release.set()
    await first


@pytest.mark.asyncio
async def test_preview_admission_respects_reserved_bytes(monkeypatch):
    settings = SimpleNamespace(
        restore_preview_cpu_concurrency=1,
        restore_preview_cpu_timeout=5.0,
        restore_preview_cpu_waiters=8,
        restore_preview_admission_concurrency=2,
        restore_preview_admission_waiters=0,
        restore_preview_admission_max_bytes=8 * 1024 * 1024,
        restore_preview_admission_reserve_bytes=8 * 1024 * 1024,
        restore_preview_admission_timeout=0.5,
    )
    monkeypatch.setattr(restore_preview, "get_settings", lambda: settings)
    async with restore_preview._preview_admission():
        with pytest.raises(RestorePreviewError) as raised:
            async with restore_preview._preview_admission():
                pass
    assert raised.value.detail["code"] == "preview_busy"


def test_material_receipt_cannot_be_mutated_after_construction():
    material = restore_preview.Material(
        source="ledger", generation_id=1, job_id=1, generation=1,
        uuid="u", sha256="s", size=1, state="sent", source_hash="h",
        manifest_created_at=None, created_at=None, job_created_at=None,
        job_status="done", job_kind="restore", has_payload=True,
        receipt_complete=True, is_current_pointer=True, preview_ready=True,
        receipt={"state": "sent", "complete": True}, payload="{}",
    )
    with pytest.raises(TypeError):
        material.receipt["state"] = "changed"


@pytest.mark.asyncio
async def test_cancelled_queued_worker_releases_its_queue_reservation(monkeypatch):
    monkeypatch.setattr(
        restore_preview,
        "get_settings",
        lambda: SimpleNamespace(
            restore_preview_cpu_concurrency=1,
            restore_preview_cpu_timeout=5.0,
            restore_preview_cpu_waiters=1,
        ),
    )
    release = threading.Event()
    entered = threading.Event()

    def work():
        entered.set()
        release.wait(timeout=2)
        return "done"

    first = asyncio.create_task(_run_preview_cpu(work))
    await asyncio.sleep(0.02)
    assert entered.is_set()

    queued = asyncio.create_task(_run_preview_cpu(lambda: "queued"))
    await asyncio.sleep(0.02)
    queued.cancel()
    with pytest.raises(asyncio.CancelledError):
        await queued

    # The cancelled waiter released its queue reservation; a new waiter can
    # now be accepted while the first worker still owns the execution slot.
    third = asyncio.create_task(_run_preview_cpu(lambda: "third"))
    await asyncio.sleep(0.02)
    release.set()
    assert await first == "done"
    assert await third == "third"
