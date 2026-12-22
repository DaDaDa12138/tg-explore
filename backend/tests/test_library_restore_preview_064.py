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
