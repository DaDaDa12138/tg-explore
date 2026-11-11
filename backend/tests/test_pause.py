"""Pausing an account stops claims and catch-up without touching its rules."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from app.api.routes_accounts import _set_paused
from app.db.models import Account, Destination, Source
from app.obs.events import EventBus
from app.queue.worker import DeliveryWorker
from app.telegram.runtime import AccountRuntime, SourceRef
from fastapi import HTTPException


class FakeRuntimes:
    def __init__(self, runtime=None):
        self.runtime = runtime

    def get(self, account_id):
        return self.runtime if account_id == 1 else None


class FakeWorker:
    def __init__(self):
        self.wakes = 0

    def wake(self):
        self.wakes += 1


async def _seed(db):
    async with db.write() as session:
        session.add(Account(id=1, phone="+10000000003", status="online"))
        session.add(Destination(account_id=1, channel_id=777, title="目标频道"))
        session.add(Source(id=1, account_id=1, channel_id=111, title="src", last_msg_id=0))


def _worker_runtime(db, settings):
    return SimpleNamespace(
        account_id=1,
        db=db,
        settings=settings,
        client=object(),
        paused=True,
        throttled_for=lambda: 0,
    )


async def test_a_paused_account_claims_nothing(db, settings):
    await _seed(db)
    runtime = _worker_runtime(db, settings)
    worker = DeliveryWorker(runtime, 777)
    claimed: list[int] = []

    async def fake_claim():
        claimed.append(1)
        return None

    worker._claim = fake_claim
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(worker._run(), 0.2)
    assert claimed == []

    runtime.paused = False
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(worker._run(), 0.2)
    assert claimed, "a resumed account must go back to claiming rows"


async def test_a_paused_account_stops_catchup(db, settings):
    await _seed(db)
    runtime = AccountRuntime(settings=settings, db=db, box=None, bus=EventBus(), account_id=1)
    runtime.paused = True

    class FakeClient:
        def __getattr__(self, name):  # pragma: no cover - must not be reached
            raise AssertionError("a paused account must not touch Telegram")

    runtime.client = FakeClient()
    ref = SourceRef(id=1, channel_id=111, access_hash=42, title="src", head_msg_id=9)
    assert await runtime.catchup_source(ref) == 0


async def test_pausing_is_stored_and_reaches_the_runtime(db):
    await _seed(db)
    runtime = SimpleNamespace(paused=False, workers={"777": FakeWorker()})
    result = await _set_paused(1, True, db, FakeRuntimes(runtime))
    assert result == {"ok": True, "paused": True}
    assert runtime.paused is True
    async with db.read() as session:
        account = await session.get(Account, 1)
    assert account.paused is True


async def test_resuming_wakes_every_worker(db):
    await _seed(db)
    workers = {"777": FakeWorker(), "778": FakeWorker()}
    runtime = SimpleNamespace(paused=True, workers=workers)
    await _set_paused(1, True, db, FakeRuntimes(runtime))
    await _set_paused(1, False, db, FakeRuntimes(runtime))
    assert runtime.paused is False
    assert [worker.wakes for worker in workers.values()] == [1, 1]
    async with db.read() as session:
        account = await session.get(Account, 1)
    assert account.paused is False


async def test_pausing_an_unknown_account_is_a_404(db):
    with pytest.raises(HTTPException) as info:
        await _set_paused(99, True, db, FakeRuntimes())
    assert info.value.status_code == 404
