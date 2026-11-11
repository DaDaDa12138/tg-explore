"""Isolation between accounts: no endpoint may answer for another account.

Every query here used to be scoped by a bare channel id, which is ambiguous once a
second Telegram account joins: two accounts can watch (and post to) the same
channel, and queue rows, jobs and events must still belong to exactly one of them.
"""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from app.api.routes_backfills import cancel_backfill, list_backfills
from app.api.routes_debug import inspect_tasks
from app.api.routes_destinations import list_destinations
from app.api.routes_folders import list_sources
from app.api.routes_routes import RouteCreate, create_route
from app.db.models import (
    D_SENT,
    Account,
    BackfillJob,
    Delivery,
    Destination,
    Folder,
    FolderSource,
    Route,
    Source,
)
from app.pipeline.ingest import Ingestor
from app.queue.worker import DeliveryWorker
from app.utils import now
from fastapi import HTTPException
from telethon.tl import types


async def _seed(db):
    async with db.write() as session:
        for index in (1, 2):
            session.add(Account(id=index, phone=f"+1000000000{index}", status="online"))
        await session.flush()
        for index in (1, 2):
            folder = Folder(account_id=index, folder_id=2, title=f"分组{index}")
            source = Source(id=index, account_id=index, channel_id=111, title=f"来源{index}", baselined=True)
            # Both accounts post into the very same channel.
            destination = Destination(id=index, account_id=index, channel_id=500, title=f"目标{index}", can_post=True)
            session.add_all([folder, source, destination])
            await session.flush()
            session.add(FolderSource(folder_id=folder.id, source_id=source.id))
            session.add(
                Route(
                    id=index,
                    account_id=index,
                    folder_id=folder.id,
                    destination_id=destination.id,
                    mode="forward",
                    enabled=True,
                )
            )


# --- backfill jobs ---------------------------------------------------------
async def test_backfill_history_is_scoped_to_one_account(db):
    await _seed(db)
    async with db.write() as session:
        session.add_all(
            [
                BackfillJob(route_id=1, status="finished", total=5, done=5, skipped=0),
                BackfillJob(route_id=2, status="finished", total=9, done=9, skipped=0),
            ]
        )

    mine = await list_backfills(route_id=None, account_id=1, limit=50, db=db, _user=None)

    assert [job["route_id"] for job in mine["items"]] == [1]


async def test_a_job_of_another_account_cannot_be_cancelled(db):
    await _seed(db)
    async with db.write() as session:
        job = BackfillJob(route_id=2, status="running", total=0, done=0, skipped=0)
        session.add(job)
        await session.flush()
        job_id = job.id

    with pytest.raises(HTTPException) as info:
        await cancel_backfill(job_id=job_id, account_id=1, db=db, _user=None)
    assert info.value.status_code == 404

    async with db.read() as session:
        assert (await session.get(BackfillJob, job_id)).status == "running"


# --- folder / source listing ----------------------------------------------
async def test_a_folder_of_another_account_looks_missing(db):
    await _seed(db)

    # Folder 1 belongs to account 1; asking for it as account 2 must not list it.
    assert await list_sources(account_id=2, folder_id=1, db=db, _user=None) == []
    own = await list_sources(account_id=1, folder_id=1, db=db, _user=None)
    assert [source["title"] for source in own] == ["来源1"]


# --- rule creation ---------------------------------------------------------
class _NoRuntimes:
    def get(self, account_id):
        return None


async def test_a_route_cannot_point_at_another_accounts_destination(db):
    await _seed(db)
    payload = RouteCreate(account_id=2, destination_id=1, source_id=2, mode="forward")

    with pytest.raises(HTTPException) as info:
        await create_route(payload, db=db, runtimes=_NoRuntimes(), _user=None)
    assert info.value.status_code == 404


async def test_a_route_cannot_point_at_another_accounts_source(db):
    await _seed(db)
    payload = RouteCreate(account_id=2, destination_id=2, source_id=1, mode="forward")

    with pytest.raises(HTTPException) as info:
        await create_route(payload, db=db, runtimes=_NoRuntimes(), _user=None)
    assert info.value.status_code == 404


# --- destination statistics ------------------------------------------------
async def test_destination_numbers_do_not_add_up_across_accounts(db):
    await _seed(db)
    older = now() - timedelta(hours=2)
    async with db.write() as session:
        session.add_all(
            [
                Delivery(
                    route_id=1,
                    source_id=1,
                    src_channel_id=111,
                    src_msg_id=900,
                    dst_channel_id=500,
                    status=D_SENT,
                    strategy="forward",
                    origin="live",
                    attempts=1,
                    sent_at=older,
                ),
                Delivery(
                    route_id=2,
                    source_id=2,
                    src_channel_id=111,
                    src_msg_id=901,
                    dst_channel_id=500,
                    status=D_SENT,
                    strategy="forward",
                    origin="live",
                    attempts=1,
                    sent_at=now(),
                ),
            ]
        )

    body = await list_destinations(account_id=1, db=db, _user=None)

    assert len(body) == 1
    assert body[0]["stats"]["sent_24h"] == 1, "the other account's delivery must not be counted"
    assert body[0]["stats"]["last_sent_at"].startswith(older.date().isoformat())


# --- diagnostics -----------------------------------------------------------
async def test_task_snapshot_keeps_the_account_dimension():
    first = SimpleNamespace(
        workers={1: SimpleNamespace(dst_channel_id=500, _task=None)},
    )
    second = SimpleNamespace(
        workers={1: SimpleNamespace(dst_channel_id=600, _task=None)},
    )
    runtimes = SimpleNamespace(runtimes={1: first, 2: second})

    body = await inspect_tasks(runtimes=runtimes, _user=None)

    assert set(body["workers"]) == {"1:1", "2:1"}
    assert body["workers"]["2:1"]["account_id"] == 2
    assert body["workers"]["2:1"]["destination"] == 600


# --- events ----------------------------------------------------------------
class _Bus:
    def __init__(self):
        self.events: list[dict] = []

    def publish(self, event: dict) -> None:
        self.events.append(event)


def _photo(message_id: int, photo_id: int) -> SimpleNamespace:
    photo = types.Photo(id=photo_id, access_hash=1, file_reference=b"", date=None, sizes=[], dc_id=2)
    return SimpleNamespace(
        id=message_id,
        message="caption",
        media=types.MessageMediaPhoto(photo=photo),
        photo=photo,
        document=None,
        action=None,
        grouped_id=None,
    )


async def test_queued_events_say_which_account_they_belong_to(db, settings):
    await _seed(db)
    bus = _Bus()
    async with db.read() as session:
        source = await session.get(Source, 2)

    await Ingestor(db, 2, settings, bus).enqueue(source, [_photo(10, 777)])

    queued = [event for event in bus.events if event["type"] == "queued"]
    assert queued and all(event["account_id"] == 2 for event in queued)


class _Sender:
    last_strategy = "forward"

    def __init__(self, failure=None):
        self.failure = failure

    async def send(self, **kwargs):
        if self.failure is not None:
            raise self.failure
        return [7000]


class _Limiter:
    async def acquire(self, dst_channel_id: int) -> None:
        pass

    def penalise(self, dst_channel_id: int, seconds: int) -> None:
        pass


class _Client:
    async def get_messages(self, peer, ids):
        return [SimpleNamespace(id=ids[0], message="m", media=None, document=None, entities=None, grouped_id=None)]


def _worker_runtime(db, settings, *, account_id=2, sender=None):
    runtime = SimpleNamespace(
        account_id=account_id,
        db=db,
        settings=settings,
        client=_Client(),
        sender=sender or _Sender(),
        limiter=_Limiter(),
        bus=_Bus(),
    )

    async def note_flood(seconds: int) -> None:
        pass

    async def on_session_revoked(message: str) -> None:
        pass

    runtime.note_flood = note_flood
    runtime.on_session_revoked = on_session_revoked
    return runtime


async def _queued_row(db, *, msg_id=200):
    async with db.write() as session:
        session.add(
            Delivery(
                route_id=2,
                source_id=2,
                src_channel_id=111,
                src_msg_id=msg_id,
                dst_channel_id=500,
                status="pending",
                next_attempt_at=now(),
            )
        )


async def test_delivery_events_say_which_account_they_belong_to(db, settings):
    await _seed(db)
    await _queued_row(db)
    runtime = _worker_runtime(db, settings)
    worker = DeliveryWorker(runtime, 500, route_id=2)

    await worker._process(await worker._claim())

    delivered = [event for event in runtime.bus.events if event["type"] == "delivered"]
    assert delivered and delivered[0]["account_id"] == 2


async def test_failure_events_say_which_account_they_belong_to(db, settings):
    from app.pipeline.deliver import SendFailure

    await _seed(db)
    await _queued_row(db)
    runtime = _worker_runtime(db, settings)
    worker = DeliveryWorker(runtime, 500, route_id=2)
    claimed = await worker._claim()

    # _run() is what turns a SendFailure into a retry; here only the event matters.
    await worker._fail(claimed, SendFailure("NETWORK", "reset", retryable=True))

    failed = [event for event in runtime.bus.events if event["type"] == "failed"]
    assert failed and failed[0]["account_id"] == 2
    assert failed[0]["status"] == "pending"
