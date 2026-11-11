"""Stability features: flood gate, watchdog, backfill jobs, maintenance, locking."""
from __future__ import annotations

import asyncio
import os
import sqlite3
import time
from datetime import timedelta

from app.db.maintenance import prune_once, reset_running_jobs, sweep_temp
from app.db.models import (
    D_SENT,
    JOB_CANCELLED,
    JOB_FAILED,
    JOB_FINISHED,
    JOB_RUNNING,
    STATUS_FLOOD,
    STATUS_NEED_LOGIN,
    STATUS_OFFLINE,
    STATUS_ONLINE,
    Account,
    BackfillJob,
    Dedupe,
    Delivery,
    Destination,
    Route,
    Source,
)
from app.obs.events import EventBus
from app.system.lock import InstanceLock
from app.telegram.runtime import AccountRuntime, RuntimeManager
from app.utils import now
from sqlalchemy import select
from telethon import errors


async def _seed(db):
    async with db.write() as session:
        session.add(Account(id=1, phone="+10000000002", status=STATUS_ONLINE))
        session.add(Destination(id=1, account_id=1, channel_id=500, title="dst", can_post=True))
        session.add(Source(id=1, account_id=1, channel_id=111, title="src", baselined=True))
        session.add(
            Route(id=1, account_id=1, source_id=1, destination_id=1, mode="forward", enabled=True)
        )


def _runtime(settings, db):
    return AccountRuntime(settings=settings, db=db, box=None, bus=EventBus(), account_id=1)


async def _status(db) -> str:
    async with db.read() as session:
        return (await session.get(Account, 1)).status


# --- flood gate ------------------------------------------------------------
async def test_note_flood_keeps_the_longest_window(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)
    await runtime.note_flood(120)
    await runtime.note_flood(5)
    # A second worker reporting a shorter wait must not release the account early.
    assert 110 < runtime.throttled_for() <= 120
    assert await _status(db) == STATUS_FLOOD

    async with db.read() as session:
        account = await session.get(Account, 1)
    assert account.flood_until is not None


async def test_expired_flood_window_puts_the_account_back_online(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.flood_until = now() - timedelta(seconds=1)
    async with db.write() as session:
        account = await session.get(Account, 1)
        account.status = STATUS_FLOOD
        account.flood_until = runtime.flood_until

    await runtime._clear_flood_window()

    assert runtime.throttled_for() == 0
    assert await _status(db) == STATUS_ONLINE
    async with db.read() as session:
        assert (await session.get(Account, 1)).flood_until is None


async def test_flood_recovery_does_not_mask_a_dead_session(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.flood_until = now() - timedelta(seconds=1)
    async with db.write() as session:
        account = await session.get(Account, 1)
        account.status = STATUS_NEED_LOGIN

    await runtime._clear_flood_window()
    # The wait is over, but the account still needs a new login.
    assert await _status(db) == STATUS_NEED_LOGIN


# --- watchdog --------------------------------------------------------------
class _WatchClient:
    def __init__(self, connected=True, connect_error=None, me_error=None):
        self.connected = connected
        self.connect_error = connect_error
        self.me_error = me_error
        self.connects = 0
        self.me_calls = 0

    def is_connected(self):
        return self.connected

    async def connect(self):
        self.connects += 1
        if self.connect_error is not None:
            raise self.connect_error
        self.connected = True

    async def get_me(self):
        self.me_calls += 1
        if self.me_error is not None:
            raise self.me_error


async def test_watchdog_reconnects_a_dropped_connection(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.client = _WatchClient(connected=False)

    await runtime._check_health()
    assert runtime.client.connects == 1
    assert await _status(db) == STATUS_ONLINE


async def test_watchdog_gives_up_after_three_failed_reconnects(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.client = _WatchClient(connected=False, connect_error=OSError("no route to host"))

    for _ in range(2):
        await runtime._check_health()
    assert await _status(db) == STATUS_ONLINE

    await runtime._check_health()
    assert await _status(db) == STATUS_OFFLINE


async def test_watchdog_records_a_heartbeat(db, settings):
    """A quiet account still has to look alive: the getMe probe is the heartbeat."""
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.client = _WatchClient()
    assert runtime.last_heartbeat_at is None

    await runtime._check_health()
    assert runtime.last_heartbeat_at is not None


async def test_watchdog_detects_a_revoked_session(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.client = _WatchClient(me_error=errors.AuthKeyUnregisteredError(request=None))

    await runtime._check_health()
    assert await _status(db) == STATUS_NEED_LOGIN


# --- backfill jobs ---------------------------------------------------------
class _HistoryClient:
    def __init__(self, messages):
        self.messages = messages
        self.requests = []

    def iter_messages(self, peer, limit=None):
        self.requests.append({"peer": peer, "limit": limit})

        async def gen():
            for message in self.messages[:limit]:
                yield message

        return gen()


class _Message:
    def __init__(self, msg_id):
        self.id = msg_id
        self.grouped_id = None


class _Ingestor:
    def __init__(self, created=2, skipped=1):
        self.created = created
        self.skipped = skipped
        self.calls = []

    async def enqueue(self, ref, messages, origin="live"):
        self.calls.append({"ref": ref, "ids": [m.id for m in messages], "origin": origin})
        return {"created": self.created, "skipped": self.skipped, "routes": 1}


async def _run_job(runtime):
    assert runtime._bg, "backfill must run in the background"
    await asyncio.gather(*list(runtime._bg))


async def test_backfill_runs_as_a_job_and_records_progress(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.client = _HistoryClient([_Message(3), _Message(2), _Message(1)])
    runtime.ingestor = _Ingestor(created=2, skipped=1)

    started = await runtime.backfill(1, limit=10)
    assert started["status"] == JOB_RUNNING
    await _run_job(runtime)

    async with db.read() as session:
        job = await session.get(BackfillJob, started["job_id"])
    assert job.status == JOB_FINISHED
    assert (job.total, job.done, job.skipped) == (3, 3, 1)
    assert job.finished_at is not None
    # Messages are handed over oldest first, and the cursor is not moved.
    assert runtime.ingestor.calls[0]["ids"] == [1, 2, 3]
    assert runtime.ingestor.calls[0]["origin"] == "backfill"
    async with db.read() as session:
        assert (await session.get(Source, 1)).last_msg_id in (0, None)


class _FloodedHistoryClient(_HistoryClient):
    """Fails the first read with a flood wait, then behaves."""

    def __init__(self, messages):
        super().__init__(messages)
        self.attempts = 0

    def iter_messages(self, peer, limit=None):
        self.attempts += 1
        if self.attempts == 1:
            async def boom():
                raise errors.FloodWaitError(request=None, capture=1)
                yield  # pragma: no cover - unreachable, keeps this a generator

            return boom()
        return super().iter_messages(peer, limit)


async def test_a_flooded_backfill_source_is_retried_not_dropped(db, settings):
    # One flooded read used to fail the whole job: the folder's remaining sources
    # were never read and the operator saw 'failed' with a flood message.
    await _seed(db)
    runtime = _runtime(settings, db)
    client = _FloodedHistoryClient([_Message(1), _Message(2)])
    runtime.client = client
    runtime.ingestor = _Ingestor()

    started = await runtime.backfill(1, limit=10)
    await _run_job(runtime)

    async with db.read() as session:
        job = await session.get(BackfillJob, started["job_id"])
    assert job.status == JOB_FINISHED
    assert client.attempts == 2
    assert runtime.ingestor.calls[0]["ids"] == [1, 2]


async def test_a_cancelled_backfill_stops_without_enqueueing(db, settings):
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.client = _HistoryClient([_Message(1)])
    runtime.ingestor = _Ingestor()
    async with db.write() as session:
        session.add(BackfillJob(id=7, route_id=1, status=JOB_CANCELLED, params={"limit": 5}))

    await runtime._run_backfill(7)
    assert runtime.ingestor.calls == []
    async with db.read() as session:
        assert (await session.get(BackfillJob, 7)).status == JOB_CANCELLED


async def test_reset_running_jobs_marks_leftovers_as_failed(db, settings):
    await _seed(db)
    async with db.write() as session:
        session.add(BackfillJob(route_id=1, status=JOB_RUNNING, params={}))
        session.add(BackfillJob(route_id=1, status=JOB_FINISHED, params={}, finished_at=now()))

    assert await reset_running_jobs(db) == 1
    async with db.read() as session:
        rows = (await session.scalars(select(BackfillJob).order_by(BackfillJob.id))).all()
    assert [row.status for row in rows] == [JOB_FAILED, JOB_FINISHED]
    assert rows[0].error == "interrupted by a restart"


# --- maintenance -----------------------------------------------------------
async def test_prune_once_only_drops_old_rows(db, settings):
    await _seed(db)
    old = now() - timedelta(days=30)
    async with db.write() as session:
        session.add(Dedupe(account_id=1, fingerprint="old", created_at=old))
        session.add(Dedupe(account_id=1, fingerprint="new"))
        session.add(BackfillJob(route_id=1, status=JOB_FINISHED, params={}, finished_at=old))
        session.add(BackfillJob(route_id=1, status=JOB_RUNNING, params={}, finished_at=old))
        session.add(BackfillJob(route_id=1, status=JOB_FINISHED, params={}, finished_at=now()))

    removed = await prune_once(db, dedupe_days=7, job_days=30)
    assert removed == {"dedupe": 1, "jobs": 1, "orphans": 0, "deliveries": 0, "traffic": 0, "host_samples": 0}
    async with db.read() as session:
        assert (await session.scalars(select(Dedupe))).all()[0].fingerprint == "new"
        jobs = (await session.scalars(select(BackfillJob))).all()
    # A running job is never pruned, even if its timestamp looks old.
    assert sorted(job.status for job in jobs) == [JOB_FINISHED, JOB_RUNNING]


async def test_prune_once_drops_deliveries_of_deleted_routes(db, settings):
    """A route deleted by an older build left its deliveries behind."""
    await _seed(db)
    async with db.write() as session:
        session.add(
            Delivery(
                route_id=1,
                source_id=1,
                src_channel_id=111,
                src_msg_id=2,
                dst_channel_id=500,
                status=D_SENT,
                strategy="forward",
                origin="live",
                attempts=1,
            )
        )

    # Foreign keys are enforced by the app, so the leftover row is written the way
    # the old build left it: straight into SQLite, pointing at a route that is gone.
    stamp = now().strftime("%Y-%m-%d %H:%M:%S.%f")
    with sqlite3.connect(settings.db_file) as raw:
        raw.execute(
            "insert into deliveries (route_id, source_id, src_channel_id, src_msg_id, strategy, status,"
            " origin, attempts, dst_channel_id, next_attempt_at, received_at, created_at, updated_at)"
            " values (99, 1, 111, 1, 'forward', 'sent', 'live', 1, 500, ?, ?, ?, ?)",
            (stamp, stamp, stamp, stamp),
        )

    removed = await prune_once(db, dedupe_days=7)
    assert removed["orphans"] == 1
    async with db.read() as session:
        rows = (await session.scalars(select(Delivery))).all()
    assert [row.src_msg_id for row in rows] == [2]


async def test_prune_once_honours_the_delivery_retention_window(db, settings):
    await _seed(db)
    old = now() - timedelta(days=200)
    async with db.write() as session:
        session.add(
            Delivery(
                route_id=1,
                source_id=1,
                src_channel_id=111,
                src_msg_id=10,
                dst_channel_id=500,
                status=D_SENT,
                strategy="forward",
                origin="live",
                attempts=1,
                received_at=old,
            )
        )
        session.add(
            Delivery(
                route_id=1,
                source_id=1,
                src_channel_id=111,
                src_msg_id=11,
                dst_channel_id=500,
                status=D_SENT,
                strategy="forward",
                origin="live",
                attempts=1,
            )
        )

    assert (await prune_once(db, dedupe_days=7))["deliveries"] == 0
    removed = await prune_once(db, dedupe_days=7, delivery_days=180)
    assert removed["deliveries"] == 1
    async with db.read() as session:
        rows = (await session.scalars(select(Delivery))).all()
    assert [row.src_msg_id for row in rows] == [11]


# --- instance lock ---------------------------------------------------------
def test_second_instance_cannot_take_the_lock(tmp_path):
    first = InstanceLock(tmp_path / ".instance.lock")
    second = InstanceLock(tmp_path / ".instance.lock")
    try:
        assert first.acquire() is True
        assert second.acquire() is False
        assert "pid=" in second.owner
    finally:
        first.release()
    third = InstanceLock(tmp_path / ".instance.lock")
    try:
        assert third.acquire() is True
    finally:
        third.release()


def test_lock_can_be_disabled(tmp_path):
    lock = InstanceLock(tmp_path / ".instance.lock", enabled=False)
    assert lock.acquire() is True
    assert not (tmp_path / ".instance.lock").exists()


# --- API -------------------------------------------------------------------
def _insert_job(settings, route_id=1, status=JOB_RUNNING):
    connection = sqlite3.connect(settings.db_file)
    try:
        cursor = connection.execute(
            "insert into backfill_jobs (route_id, status, params, total, done, skipped, created_at, updated_at)"
            " values (?, ?, '{}', 0, 0, 0, datetime('now'), datetime('now'))",
            (route_id, status),
        )
        connection.commit()
        return cursor.lastrowid
    finally:
        connection.close()


def test_backfill_jobs_are_listed_and_cancelled(client, admin, settings):
    job_id = _insert_job(settings)
    listed = client.get("/api/backfills").json()["items"]
    assert [job["id"] for job in listed] == [job_id]
    assert listed[0]["status"] == JOB_RUNNING

    cancelled = client.post(f"/api/backfills/{job_id}/cancel", headers={"x-csrf-token": admin})
    assert cancelled.status_code == 200
    assert cancelled.json()["status"] == JOB_CANCELLED

    again = client.post(f"/api/backfills/{job_id}/cancel", headers={"x-csrf-token": admin})
    assert again.json() == {"ok": False, "status": JOB_CANCELLED}


def test_cancelling_an_unknown_job_is_404(client, admin):
    assert client.post("/api/backfills/999/cancel", headers={"x-csrf-token": admin}).status_code == 404


def test_logs_endpoint_reads_the_ring_buffer(client, admin):
    import logging

    logging.getLogger("app.pipeline.deliver").info("sent message 1")
    logging.getLogger("app.pipeline.deliver").error("send failed")
    items = client.get("/api/logs", params={"level": "ERROR", "limit": 20}).json()
    assert items, "the diagnostics page must see real log lines"
    assert all(item["level"] in {"ERROR", "CRITICAL"} for item in items)
    assert any("send failed" in item["message"] for item in items)


def test_system_info_reports_this_process(client, admin):
    body = client.get("/api/system/info").json()
    assert body["counts"]["accounts"] == 0
    assert body["database"]["file"]
    assert body["instance"]["owner"].startswith("pid=")
    assert body["uptime_seconds"] >= 0
    # The cleanup loop reports itself here; null until the first pass has run.
    assert "maintenance" in body
    assert set(body["maintenance"]) == {"last_run", "removed", "quiet"}


def test_backup_downloads_a_valid_sqlite_file(client, admin):
    response = client.get("/api/system/backup")
    assert response.status_code == 200
    assert response.content.startswith(b"SQLite format 3\x00")
    assert "attachment" in response.headers["content-disposition"]


def test_sweep_temp_only_drops_files_past_their_keep_window(tmp_path):
    """A half-downloaded file is kept for the retry, but not forever."""
    # The live layout is media/<account_id>/d<delivery>_<channel>_<msg>.mp4.
    account = tmp_path / "2"
    account.mkdir()
    old = account / "d1_2_3.mp4"
    old.write_bytes(b"x" * 10)
    fresh = account / "d1_2_4.mp4"
    fresh.write_bytes(b"y" * 10)
    past = time.time() - 48 * 3600
    os.utime(old, (past, past))

    removed = sweep_temp(tmp_path, 24.0)

    assert removed == 1
    assert not old.exists()
    assert fresh.exists()


async def test_the_maintenance_pass_sweeps_temp_files_under_the_media_root(db, settings):
    """The loop used to crash on an attribute that only AccountRuntime has."""
    manager = RuntimeManager(settings=settings, db=db, box=None, bus=EventBus())
    account_dir = settings.media_dir / "1"
    account_dir.mkdir(parents=True)
    stale = account_dir / "d9_1_2.mp4"
    stale.write_bytes(b"x" * 10)
    past = time.time() - 48 * 3600
    os.utime(stale, (past, past))

    removed = await manager.maintenance_once()

    assert removed["temp"] == 1
    assert not stale.exists()
    assert manager.maintenance["last_run"]