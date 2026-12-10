"""Delivery worker: claim -> send -> record, plus the retry/pause branches."""
from __future__ import annotations

import asyncio
import time
from datetime import datetime, timedelta
from types import SimpleNamespace

from app.db.models import (
    D_FAILED,
    D_PENDING,
    D_SENDING,
    D_SENT,
    D_SKIPPED,
    Account,
    Delivery,
    Destination,
    Route,
    Source,
)
from app.pipeline.deliver import SendFailure
from app.queue import worker as worker_module
from app.queue.worker import DeliveryWorker, reset_stuck
from app.utils import now
from sqlalchemy import select
from telethon import types


class FakeSender:
    def __init__(self, fail: SendFailure | None = None):
        self.fail = fail
        self.sent: list[list[int]] = []
        self.threads: list[dict] = []
        self.last_strategy = "forward"
        self.attribution: list[bool] = []

    async def send(self, *, mode, auto_reupload, transform_json, source, destination, messages, attribution=False):
        self.attribution.append(attribution)
        if self.fail is not None:
            raise self.fail
        self.sent.append([m.id for m in messages])
        self.last_strategy = "copy" if mode == "copy" else "forward"
        return [7000 + index for index in range(len(messages))]

    async def send_thread(self, *, thread, on_chunk=None, **kwargs):
        if self.fail is not None:
            raise self.fail
        self.threads.append(dict(thread))
        for done in range(thread.get("done", 0) + 1, thread.get("done", 0) + 3):
            # The real sender keeps its byte budget in this same dict.
            thread["bytes"] = int(thread.get("bytes") or 0) + 1024**3
            if on_chunk is not None:
                await on_chunk(done, [_message(900 + done)], done == 1)
        self.last_strategy = "copy"
        return [8000, 8001]


class FakeLimiter:
    def __init__(self):
        self.acquired: list[int] = []
        self.penalised: list[tuple[int, int]] = []

    async def acquire(self, dst_channel_id: int) -> None:
        self.acquired.append(dst_channel_id)

    def penalise(self, dst_channel_id: int, seconds: int) -> None:
        self.penalised.append((dst_channel_id, seconds))


class FakeBus:
    def __init__(self):
        self.events: list[dict] = []

    def publish(self, event: dict) -> None:
        self.events.append(event)


class FakeClient:
    def __init__(self, messages):
        self.messages = messages
        self.requested: list[list[int]] = []

    async def get_messages(self, peer, ids):
        self.requested.append(list(ids))
        return [m for m in self.messages if m.id in ids]


def _message(message_id: int, grouped_id=None):
    return SimpleNamespace(
        id=message_id,
        message=f"m{message_id}",
        media=None,
        document=None,
        entities=None,
        grouped_id=grouped_id,
        web_preview=None,
    )


async def _seed(db, *, mode="forward", grouped=None, count=1, attribution=None, filter_json=None):
    async with db.write() as session:
        account = Account(phone="+10000000002", status="online")
        session.add(account)
        await session.flush()
        source = Source(account_id=account.id, channel_id=111, access_hash=9, title="Source")
        destination = Destination(account_id=account.id, channel_id=555, access_hash=8, title="Target")
        session.add_all([source, destination])
        await session.flush()
        route = Route(account_id=account.id, source_id=source.id, destination_id=destination.id, mode=mode, enabled=True)
        if attribution is not None:
            route.attribution = attribution
        if filter_json is not None:
            route.filter_json = filter_json
        session.add(route)
        await session.flush()
        for offset in range(count):
            session.add(
                Delivery(
                    route_id=route.id,
                    source_id=source.id,
                    src_channel_id=111,
                    src_msg_id=100 + offset,
                    grouped_id=grouped,
                    strategy=mode,
                    status=D_PENDING,
                    origin="live",
                    attempts=0,
                    next_attempt_at=now(),
                    dst_channel_id=555,
                    received_at=now(),
                )
            )
        await session.flush()
        return {"route": route.id, "source": source.id}


def _make_runtime(db, settings, *, sender=None, client=None):
    runtime = SimpleNamespace(
        account_id=1,
        db=db,
        settings=settings,
        client=client,
        sender=sender or FakeSender(),
        limiter=FakeLimiter(),
        bus=FakeBus(),
        floods=[],
        revoked=[],
        last_transfer_at=0.0,
        thread_progress={},
        thread_turns={},
    )

    def thread_turn(channel_id: int) -> asyncio.Lock:
        lock = runtime.thread_turns.get(int(channel_id or 0))
        if lock is None:
            lock = asyncio.Lock()
            runtime.thread_turns[int(channel_id or 0)] = lock
        return lock

    async def note_flood(seconds: int) -> None:
        runtime.floods.append(seconds)

    async def on_session_revoked(message: str) -> None:
        runtime.revoked.append(message)

    runtime.thread_turn = thread_turn
    runtime.note_flood = note_flood
    runtime.on_session_revoked = on_session_revoked
    runtime.throttled_for = lambda: 0.0
    runtime.paused = False
    return runtime


async def test_claim_then_process_marks_sent(db, settings):
    ids = await _seed(db)
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    assert claimed is not None
    assert [d.src_msg_id for d in claimed["deliveries"]] == [100]
    await worker._process(claimed)

    async with db.read() as session:
        delivery = await session.get(Delivery, claimed["deliveries"][0].id)
        assert delivery.status == D_SENT
        assert delivery.attempts == 0, "a send that worked is not a failed attempt"
        assert delivery.sent_at is not None
        assert delivery.started_at is not None, "the claim stamps when the transfer begins"
        assert delivery.started_at <= delivery.sent_at
        assert delivery.dst_msg_ids == [7000]
        route = await session.get(Route, ids["route"])
        assert route.last_delivery_at is not None
        assert route.paused_reason is None
    assert runtime.sender.sent == [[100]]
    assert runtime.sender.attribution == [True], "route.attribution defaults to on"
    assert runtime.limiter.acquired == [555]
    assert [e["type"] for e in runtime.bus.events] == ["delivered"]


async def test_album_rows_each_keep_their_own_destination_id(db, settings):
    await _seed(db, grouped=4242, count=2)
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100, 4242), _message(101, 4242)]))
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    async with db.read() as session:
        rows = (
            await session.scalars(select(Delivery).where(Delivery.grouped_id == 4242).order_by(Delivery.src_msg_id))
        ).all()
    assert [row.status for row in rows] == [D_SENT, D_SENT]
    assert [row.dst_msg_ids for row in rows] == [[7000], [7001]]


async def test_slow_send_times_out_and_retries(db, settings):
    await _seed(db)

    class SlowSender(FakeSender):
        async def send(self, **kwargs):
            await asyncio.sleep(5)

    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]), sender=SlowSender())
    runtime.settings = settings.model_copy(update={"send_timeout": 0.05})
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    async with db.read() as session:
        delivery = await session.get(Delivery, claimed["deliveries"][0].id)
    assert delivery.status == D_PENDING
    assert "TIMEOUT" in (delivery.error or "")
    assert delivery.next_attempt_at is not None


async def test_worker_passes_route_attribution_flag(db, settings):
    await _seed(db, attribution=False)
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    assert runtime.sender.attribution == [False]


async def test_album_siblings_are_claimed_together(db, settings):
    await _seed(db, grouped=4242, count=3)
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100, 4242), _message(101, 4242), _message(102, 4242)]))
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    assert len(claimed["deliveries"]) == 3
    await worker._process(claimed)

    assert runtime.sender.sent == [[100, 101, 102]]
    async with db.read() as session:
        statuses = [d.status for d in (await session.scalars(__import__("sqlalchemy").select(Delivery))).all()]
    assert statuses == [D_SENT, D_SENT, D_SENT]


async def test_thread_delivery_is_claimed_alone_and_resumes(db, settings):
    """One delivery per post: the siblings of the album must not be claimed."""
    await _seed(db, grouped=4242, count=3)
    async with db.write() as session:
        head = (await session.scalars(select(Delivery).order_by(Delivery.src_msg_id))).first()
        head.thread_json = {"root": 100, "album": [100, 101, 102], "done": 1}
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    runtime.settings = settings.model_copy(update={"thread_recheck_seconds": 0})
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    assert [d.src_msg_id for d in claimed["deliveries"]] == [100]
    await worker._process(claimed)

    assert runtime.sender.threads == [{"root": 100, "album": [100, 101, 102], "done": 1}]
    assert runtime.sender.sent == [], "threads go through send_thread, not send"
    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
        assert row.status == D_SENT
        assert row.dst_msg_ids == [8000, 8001]
        assert row.thread_json["done"] == 3, "progress is written back so a retry resumes"
        siblings = (await session.scalars(select(Delivery).where(Delivery.src_msg_id != 100))).all()
    assert [item.status for item in siblings] == [D_PENDING, D_PENDING]


async def test_the_thread_budget_is_written_back_with_the_cursor(db, settings):
    await _seed(db, grouped=4242, count=1)
    async with db.write() as session:
        head = (await session.scalars(select(Delivery).order_by(Delivery.src_msg_id))).first()
        head.thread_json = {"root": 100, "album": [100], "done": 0}
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    runtime.settings = settings.model_copy(update={"thread_recheck_seconds": 0})
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
        assert row.thread_json["bytes"] == 2 * 1024**3, "the allowance must survive a retry"


async def test_the_thread_budget_starts_from_the_rows_own_traffic(db, settings):
    """The counter in thread_json only sees parts that went out; a failed attempt downloads
    again what it had already fetched. Thread 3116 recorded 14.55 GB against 19.89 GB of
    wire traffic, so the larger of the two is the honest starting point."""
    await _seed(db, grouped=4242, count=1)
    async with db.write() as session:
        head = (await session.scalars(select(Delivery).order_by(Delivery.src_msg_id))).first()
        head.thread_json = {"root": 100, "album": [100], "done": 0, "bytes": 1024**3}
        head.down_bytes = 5 * 1024**3
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    runtime.settings = settings.model_copy(update={"thread_recheck_seconds": 0})
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    assert runtime.sender.threads[0]["bytes"] == 5 * 1024**3, "the wire total wins when it is larger"


async def test_a_thread_that_stops_moving_is_cancelled(db, settings):
    """A fixed wall clock killed healthy threads; a silent one must still die."""
    await _seed(db, grouped=4242, count=2)

    class StalledSender(FakeSender):
        async def send_thread(self, *, thread, on_chunk=None, **kwargs):
            await asyncio.sleep(30)

    async with db.write() as session:
        head = (await session.scalars(select(Delivery).order_by(Delivery.src_msg_id))).first()
        head.thread_json = {"root": 100, "album": [100, 101], "done": 1}
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]), sender=StalledSender())
    runtime.settings = settings.model_copy(update={"thread_stall_timeout": 0.2})
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
    assert row.status == D_PENDING
    assert "TIMEOUT" in (row.error or "")
    assert "stalled" in (row.error or "")


async def test_a_busy_account_does_not_keep_a_dead_thread_alive(db, settings):
    """Another rule uploading is not progress for this thread."""
    await _seed(db, grouped=4242, count=2)

    class NoisySender(FakeSender):
        async def send_thread(self, *, thread, on_chunk=None, **kwargs):
            # The account keeps moving bytes, but none of them belong to this post.
            for _ in range(400):
                await asyncio.sleep(0.02)
                runtime.last_transfer_at = time.monotonic()

    async with db.write() as session:
        head = (await session.scalars(select(Delivery).order_by(Delivery.src_msg_id))).first()
        head.thread_json = {"root": 100, "album": [100, 101], "done": 1}
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]), sender=NoisySender())
    runtime.settings = settings.model_copy(update={"thread_stall_timeout": 0.2})
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
    assert row.status == D_PENDING
    assert "stalled" in (row.error or "")
    # The tag is gone once the worker is done with the delivery.
    assert claimed["deliveries"][0].id not in (runtime.thread_progress or {})


async def test_a_long_thread_survives_while_it_keeps_moving(db, settings):
    """Eight batches over 0.4s outlive the 0.15s stall window and must finish."""
    await _seed(db, grouped=4242, count=2)

    class BusySender(FakeSender):
        async def send_thread(self, *, thread, on_chunk=None, **kwargs):
            for done in range(1, 9):
                await asyncio.sleep(0.05)
                if on_chunk is not None:
                    await on_chunk(done, [_message(900 + done)], done == 1)
            return [9000]

    async with db.write() as session:
        head = (await session.scalars(select(Delivery).order_by(Delivery.src_msg_id))).first()
        head.thread_json = {"root": 100, "album": [100, 101], "done": 0}
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]), sender=BusySender())
    runtime.settings = settings.model_copy(
        update={"thread_stall_timeout": 0.15, "thread_recheck_seconds": 0}
    )
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
    assert row.status == D_SENT
    assert row.thread_json["done"] == 8
    assert row.dst_msg_ids == [9000]


class QuietSender(FakeSender):
    """Nothing new in the comments: the second look finds an empty gallery."""

    async def send_thread(self, *, thread, on_chunk=None, **kwargs):
        self.threads.append(dict(thread))
        return []


async def test_a_gallery_that_had_gone_quiet_is_not_looked_at_twice(db, settings):
    """62 of 64 second looks found nothing, and each one risked reordering the channel."""
    await _seed(db)
    async with db.write() as session:
        head = (await session.scalars(select(Delivery).order_by(Delivery.src_msg_id))).first()
        head.thread_json = {"root": 100, "album": [100], "done": 0, "settled": True}
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
    assert row.status == D_SENT, "a quiet gallery is finished, not re-opened"
    assert "checks" not in (row.thread_json or {})


async def test_a_delivered_thread_is_looked_at_once_more(db, settings):
    """Comments keep arriving after the post went out; one more look catches them."""
    await _seed(db)
    async with db.write() as session:
        head = (await session.scalars(select(Delivery).order_by(Delivery.src_msg_id))).first()
        head.thread_json = {"root": 100, "album": [100], "done": 0}
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
    assert row.status == D_PENDING, "re-opened for the second look, not finished yet"
    assert row.thread_json == {
        "root": 100,
        "album": [100],
        "done": 2,
        "checks": 1,
        # The cursor a second look resumes from: the post is behind us and the last
        # comment id that went out is 902, so only later ids can be sent again.
        "posted": True,
        "upto": 902,
        # Two chunks went out, so the post's byte allowance carries into the retry.
        "bytes": 2 * 1024**3,
    }
    assert row.next_attempt_at > now()
    assert row.dst_msg_ids == [8000, 8001], "what already went out stays recorded"


async def test_a_thread_that_sends_a_batch_forgets_its_earlier_failures(db, settings):
    """Progress is proof of health: a thread hours into a backlog is not about to die."""
    await _seed(db)
    async with db.write() as session:
        head = (await session.scalars(select(Delivery).order_by(Delivery.src_msg_id))).first()
        head.thread_json = {"root": 100, "album": [100], "done": 0}
        head.attempts = settings.max_attempts
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
    assert row.attempts == 0, "the batch that went out clears the budget"


async def test_a_restart_does_not_spend_the_retry_budget(db, settings):
    """Deploys put in-flight rows back in the queue; that is not a failed attempt."""
    await _seed(db)
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    worker = DeliveryWorker(runtime, 555)

    first = await worker._claim()
    assert first is not None
    await reset_stuck(db)

    second = await worker._claim()
    async with db.read() as session:
        row = await session.get(Delivery, second["deliveries"][0].id)
    assert row.attempts == 0
    assert row.status == D_SENDING


async def test_the_second_look_ends_quietly_when_nothing_new_arrived(db, settings):
    await _seed(db)
    async with db.write() as session:
        head = (await session.scalars(select(Delivery).order_by(Delivery.src_msg_id))).first()
        head.thread_json = {"root": 100, "album": [100], "done": 3, "checks": 1}
        head.dst_msg_ids = [8000]
        head.sent_at = now()
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]), sender=QuietSender())
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
    assert row.status == D_SENT
    assert row.dst_msg_ids == [8000], "the earlier ids are not overwritten by an empty pass"
    assert row.thread_json["checks"] == 1, "only one second look"
    assert [e["type"] for e in runtime.bus.events] == [], "a quiet second look is not a delivery"


async def test_a_post_deleted_after_delivery_stays_delivered(db, settings):
    """The thread is gone on the second look: the content is already in the channel."""
    await _seed(db)
    async with db.write() as session:
        head = (await session.scalars(select(Delivery).order_by(Delivery.src_msg_id))).first()
        head.thread_json = {"root": 100, "album": [100], "done": 2, "checks": 1}
    runtime = _make_runtime(
        db,
        settings,
        client=FakeClient([_message(100)]),
        sender=FakeSender(SendFailure("EMPTY", "nothing to send", fatal=True)),
    )
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
    assert row.status == D_SENT
    assert row.error is None


async def test_missing_source_message_is_skipped(db, settings):
    await _seed(db)
    runtime = _make_runtime(db, settings, client=FakeClient([]))
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    async with db.read() as session:
        delivery = await session.get(Delivery, claimed["deliveries"][0].id)
        assert delivery.status == "skipped"
        assert "no longer exists" in delivery.error
    assert runtime.sender.sent == []


async def test_thread_that_lost_its_source_is_skipped(db, settings):
    """A deleted post and thread can never be delivered: retrying would loop forever."""
    await _seed(db)
    async with db.write() as session:
        head = (await session.scalars(select(Delivery).order_by(Delivery.src_msg_id))).first()
        head.thread_json = {"root": 100, "album": [100], "done": 0}
    runtime = _make_runtime(
        db,
        settings,
        client=FakeClient([_message(100)]),
        sender=FakeSender(SendFailure("EMPTY", "nothing to send", fatal=True)),
    )
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
        assert row.status == "skipped"
        assert "no longer exist" in row.error


async def test_an_oversized_file_fails_only_its_own_row(db, settings):
    """2 GB is a per-file limit; the rule must keep forwarding everything else."""
    ids = await _seed(db)
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    worker = DeliveryWorker(runtime, 555)
    claimed = await worker._claim()

    await worker._fail(claimed, SendFailure("TOO_BIG", "file is 2377884556 bytes", fatal=True))

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
        assert row.status == "failed"
        route = await session.get(Route, ids["route"])
        assert route.paused_reason is None


async def test_flood_wait_requeues_and_penalises(db, settings):
    await _seed(db)
    runtime = _make_runtime(
        db,
        settings,
        client=FakeClient([_message(100)]),
        sender=FakeSender(SendFailure("FLOOD_WAIT", "too fast", flood_seconds=42)),
    )
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._fail(claimed, SendFailure("FLOOD_WAIT", "too fast", flood_seconds=42))

    async with db.read() as session:
        delivery = await session.get(Delivery, claimed["deliveries"][0].id)
        assert delivery.status == D_PENDING
        assert delivery.next_attempt_at > now()
        assert "FLOOD_WAIT" in delivery.error
    assert runtime.limiter.penalised == [(555, 42)]
    assert runtime.floods == [42]
    assert runtime.bus.events[-1]["retry_in"] == 42


async def test_transient_failure_backs_off(db, settings):
    await _seed(db)
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    worker = DeliveryWorker(runtime, 555)
    claimed = await worker._claim()

    await worker._fail(claimed, SendFailure("NETWORK", "connection reset", retryable=True))

    async with db.read() as session:
        delivery = await session.get(Delivery, claimed["deliveries"][0].id)
        assert delivery.status == D_PENDING
        assert delivery.attempts == 1
    assert runtime.bus.events[-1]["retry_in"] == 1


async def test_a_throttled_download_never_gives_up(db, settings):
    """Being flooded is the account being busy; the message is still worth sending."""
    await _seed(db)
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    worker = DeliveryWorker(runtime, 555)
    claimed = await worker._claim()
    claimed["deliveries"][0].attempts = settings.max_attempts

    await worker._fail(claimed, SendFailure("DOWNLOAD_THROTTLED", "kept throttling", retryable=True))

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
        assert row.status == D_PENDING
        assert row.next_attempt_at > now() + timedelta(seconds=600)
        assert "DOWNLOAD_THROTTLED" in row.error


async def test_permission_failure_fails_and_pauses_route(db, settings):
    ids = await _seed(db)
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    worker = DeliveryWorker(runtime, 555, route_id=ids["route"])
    claimed = await worker._claim()

    await worker._fail(claimed, SendFailure("CHAT_WRITE_FORBIDDEN", "no rights", fatal=True))

    async with db.read() as session:
        delivery = await session.get(Delivery, claimed["deliveries"][0].id)
        assert delivery.status == "failed"
        route = await session.get(Route, ids["route"])
        assert route.paused_reason.startswith("CHAT_WRITE_FORBIDDEN")
        # The whole rule is parked, not just this message: the rest of the queue
        # would otherwise burn eight attempts each against the same wall.
        assert route.enabled is False
    assert worker._halt is True


async def test_a_restarted_worker_forgets_the_park(db, settings):
    ids = await _seed(db, count=0)
    runtime = _make_runtime(db, settings, client=FakeClient([]))
    worker = DeliveryWorker(runtime, 555, route_id=ids["route"])
    worker._halt = True
    worker.start()
    try:
        assert worker._halt is False
    finally:
        await worker.stop()


async def test_a_protected_channel_without_reupload_is_skipped_not_retried(db, settings):
    """Every retry would hit the same wall, so the row is recorded as a decision."""
    await _seed(db)
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    worker = DeliveryWorker(runtime, 555)
    claimed = await worker._claim()

    await worker._fail(claimed, SendFailure("PROTECTED", "该频道禁止转发，且这条规则没有开启「重新上传」", fatal=True))

    async with db.read() as session:
        delivery = await session.get(Delivery, claimed["deliveries"][0].id)
        assert delivery.status == "skipped"
        assert delivery.error.startswith("PROTECTED: 该频道禁止转发")
        assert delivery.attempts == 0


async def test_session_revoked_flags_account(db, settings):
    await _seed(db)
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    worker = DeliveryWorker(runtime, 555)
    claimed = await worker._claim()

    await worker._fail(claimed, SendFailure("SESSION_REVOKED", "auth key unregistered", fatal=True))

    assert runtime.revoked == ["auth key unregistered"]
    async with db.read() as session:
        delivery = await session.get(Delivery, claimed["deliveries"][0].id)
        assert delivery.status == "failed"


async def test_workers_are_scoped_to_their_own_rule(db, settings):
    """Two rules pointing at the same destination must not steal each other's rows."""
    async with db.write() as session:
        account = Account(phone="+10000000003", status="online")
        session.add(account)
        await session.flush()
        source = Source(account_id=account.id, channel_id=111, access_hash=9, title="Source")
        destination = Destination(account_id=account.id, channel_id=555, access_hash=8, title="Target")
        session.add_all([source, destination])
        await session.flush()
        first = Route(account_id=account.id, source_id=source.id, destination_id=destination.id, mode="forward", enabled=True)
        second = Route(account_id=account.id, source_id=source.id, destination_id=destination.id, mode="forward", enabled=True)
        session.add_all([first, second])
        await session.flush()
        for route, msg_id in ((first, 100), (second, 200)):
            session.add(
                Delivery(
                    route_id=route.id,
                    source_id=source.id,
                    src_channel_id=111,
                    src_msg_id=msg_id,
                    strategy="forward",
                    status=D_PENDING,
                    origin="live",
                    attempts=0,
                    next_attempt_at=now(),
                    dst_channel_id=555,
                    received_at=now(),
                )
            )
        await session.flush()
        first_id, second_id = first.id, second.id

    runtime = _make_runtime(db, settings, client=FakeClient([_message(100), _message(200)]))
    left = DeliveryWorker(runtime, 555, route_id=first_id)
    right = DeliveryWorker(runtime, 555, route_id=second_id)

    assert (await left._claim())["deliveries"][0].src_msg_id == 100
    assert (await right._claim())["deliveries"][0].src_msg_id == 200
    assert await left._claim() is None


async def test_reset_stuck_returns_rows_to_queue(db, settings):
    from app.queue.worker import reset_stuck

    await _seed(db)
    async with db.write() as session:
        delivery = (await session.scalars(__import__("sqlalchemy").select(Delivery))).first()
        delivery.status = "sending"

    assert await reset_stuck(db) == 1
    async with db.read() as session:
        delivery = await session.get(Delivery, delivery.id)
        assert delivery.status == D_PENDING


async def _wait_until(predicate, timeout: float = 5.0) -> bool:
    """Poll a condition instead of assuming a fixed slice is enough on a loaded runner."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while loop.time() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


class SlowThreadSender(FakeSender):
    """Counts how many comment threads are being sent at the same time."""

    def __init__(self, hold: asyncio.Event | None = None) -> None:
        super().__init__()
        self.running = 0
        self.peak = 0
        self.roots: list[int] = []
        self.hold = hold

    async def send_thread(self, *, thread, on_chunk=None, **kwargs):
        self.running += 1
        self.peak = max(self.peak, self.running)
        self.roots.append(int(thread.get("root") or 0))
        try:
            if self.hold is not None:
                await self.hold.wait()
            if on_chunk is not None:
                await on_chunk(1, [_message(900)], True)
            self.last_strategy = "copy"
            return [8000]
        finally:
            self.running -= 1


async def _make_threads(db, count: int) -> None:
    async with db.write() as session:
        rows = (await session.scalars(select(Delivery).order_by(Delivery.src_msg_id))).all()
        for row in rows[:count]:
            row.thread_json = {"root": row.src_msg_id, "album": [row.src_msg_id], "done": 0}
            session.add(row)


async def _second_route(db) -> int:
    """A second rule of the same account pointing at its own destination."""
    async with db.write() as session:
        first = (await session.scalars(select(Route).order_by(Route.id))).first()
        source = Source(account_id=first.account_id, channel_id=112, access_hash=7, title="Other")
        destination = Destination(account_id=first.account_id, channel_id=777, access_hash=6, title="Elsewhere")
        session.add_all([source, destination])
        await session.flush()
        route = Route(
            account_id=first.account_id,
            source_id=source.id,
            destination_id=destination.id,
            mode="forward",
            enabled=True,
            include_comments=True,
        )
        session.add(route)
        await session.flush()
        session.add(
            Delivery(
                route_id=route.id,
                source_id=source.id,
                src_channel_id=112,
                src_msg_id=200,
                strategy="forward",
                status=D_PENDING,
                origin="live",
                attempts=0,
                next_attempt_at=now(),
                dst_channel_id=777,
                received_at=now(),
                thread_json={"root": 200, "album": [200], "done": 0},
            )
        )
        await session.flush()
        return route.id


async def test_two_threads_for_one_channel_take_turns(db, settings):
    """A thread is a queue of sends, so two of them interleaved in the channel."""
    ids = await _seed(db, count=2)
    await _make_threads(db, 2)
    hold = asyncio.Event()
    sender = SlowThreadSender(hold)
    tuned = settings.model_copy(update={"thread_concurrency": 2, "thread_recheck_seconds": 0})
    runtime = _make_runtime(db, tuned, sender=sender, client=FakeClient([_message(100), _message(101)]))
    worker = DeliveryWorker(runtime, 555, route_id=ids["route"])
    worker.start()
    try:
        await asyncio.sleep(0.4)
        assert sender.peak == 1, "43 of the last 300 threads had a stranger inside their ids"
        hold.set()
        await asyncio.sleep(0.4)
    finally:
        hold.set()
        await worker.stop()
    async with db.read() as session:
        rows = (await session.scalars(select(Delivery).order_by(Delivery.id))).all()
    assert [row.status for row in rows] == [D_SENT, D_SENT]


async def test_an_ordinary_post_does_not_jump_ahead_of_a_running_thread(db, settings):
    """Only threads may overlap: a plain post still waits for the ones claimed first."""
    ids = await _seed(db, count=2)
    await _make_threads(db, 1)
    hold = asyncio.Event()
    sender = SlowThreadSender(hold)
    tuned = settings.model_copy(update={"thread_concurrency": 2, "thread_recheck_seconds": 0})
    runtime = _make_runtime(db, tuned, sender=sender, client=FakeClient([_message(100), _message(101)]))
    worker = DeliveryWorker(runtime, 555, route_id=ids["route"])
    worker.start()
    try:
        await asyncio.sleep(0.4)
        assert sender.sent == [], "the plain post waits for the thread ahead of it"
        hold.set()
        await asyncio.sleep(0.5)
    finally:
        hold.set()
        await worker.stop()
    assert sender.sent == [[101]]


async def test_two_rules_pointing_at_different_channels_still_run_side_by_side(db, settings):
    """The turn is per destination: serialising one channel must not serialise the account."""
    ids = await _seed(db, count=1)
    await _make_threads(db, 1)
    other = await _second_route(db)
    hold = asyncio.Event()
    sender = SlowThreadSender(hold)
    tuned = settings.model_copy(update={"thread_concurrency": 2, "thread_recheck_seconds": 0})
    runtime = _make_runtime(db, tuned, sender=sender, client=FakeClient([_message(100), _message(200)]))
    runtime.thread_slots = 2
    first = DeliveryWorker(runtime, 555, route_id=ids["route"])
    second = DeliveryWorker(runtime, 555, route_id=other)
    first.start()
    second.start()
    try:
        await asyncio.sleep(0.4)
        assert sender.peak == 2, "two channels, two threads, one account"
        hold.set()
        await asyncio.sleep(0.4)
    finally:
        hold.set()
        await first.stop()
        await second.stop()


async def test_one_thread_slot_keeps_the_serial_behaviour(db, settings):
    ids = await _seed(db, count=2)
    await _make_threads(db, 2)
    hold = asyncio.Event()
    sender = SlowThreadSender(hold)
    tuned = settings.model_copy(update={"thread_concurrency": 1, "thread_recheck_seconds": 0})
    runtime = _make_runtime(db, tuned, sender=sender, client=FakeClient([_message(100), _message(101)]))
    worker = DeliveryWorker(runtime, 555, route_id=ids["route"])
    worker.start()
    try:
        await asyncio.sleep(0.4)
        assert sender.peak == 1
        hold.set()
        await asyncio.sleep(0.5)
    finally:
        hold.set()
        await worker.stop()
    assert sender.peak == 1


async def test_a_premium_account_runs_more_threads_than_the_global_default(db, settings):
    """The slot count belongs to the account, not to the deployment default."""
    ids = await _seed(db, count=1)
    await _make_threads(db, 1)
    other = await _second_route(db)
    hold = asyncio.Event()
    sender = SlowThreadSender(hold)
    tuned = settings.model_copy(update={"thread_concurrency": 1, "thread_recheck_seconds": 0})
    runtime = _make_runtime(db, tuned, sender=sender, client=FakeClient([_message(100), _message(200)]))
    runtime.thread_slots = 2
    first = DeliveryWorker(runtime, 555, route_id=ids["route"])
    second = DeliveryWorker(runtime, 555, route_id=other)
    first.start()
    second.start()
    try:
        assert await _wait_until(lambda: sender.peak == 2), (
            "the account's own slot count wins over the global default"
        )
        hold.set()
        await asyncio.sleep(0.4)
    finally:
        hold.set()
        await first.stop()
        await second.stop()


async def test_a_delivery_keeps_the_bytes_it_moved(db, settings):
    """The meter knows the account; the context tells it which delivery asked."""
    from app.obs.traffic import TrafficMeter

    await _seed(db)
    meter = TrafficMeter()
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    runtime.meter = meter

    class MeteringSender(FakeSender):
        async def send(self, **kwargs):
            ids = await super().send(**kwargs)
            meter.add(1, down=4096, up=1024)
            return ids

    runtime.sender = MeteringSender()
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._handle(claimed)

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
    assert (row.down_bytes, row.up_bytes) == (4096, 1024)
    assert meter.take_delivery(row.id) == (0, 0), "the bytes were handed to the row"


def _video(message_id: int, *, width: int, height: int, size: int = 10 * 1024 * 1024):
    message = _message(message_id)
    message.document = SimpleNamespace(
        size=size,
        attributes=[types.DocumentAttributeVideo(duration=10, w=width, h=height, supports_streaming=True)],
    )
    message.media = SimpleNamespace(document=message.document)
    return message


async def test_a_queued_video_below_the_floor_is_not_sent(db, settings):
    await _seed(db, filter_json={"min_video_short_side": 1080})
    runtime = _make_runtime(db, settings, client=FakeClient([_video(100, width=1280, height=720)]))
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    (row_id,) = [d.id for d in claimed["deliveries"]]
    await worker._process(claimed)

    async with db.read() as session:
        delivery = await session.get(Delivery, row_id)
        assert delivery.status == D_SKIPPED
        assert delivery.error.startswith("FILTERED: ")
        assert "720px" in delivery.error
    assert runtime.sender.sent == []


async def test_a_queued_video_that_still_clears_the_floor_goes_out(db, settings):
    await _seed(db, filter_json={"min_video_short_side": 1080})
    runtime = _make_runtime(db, settings, client=FakeClient([_video(100, width=1920, height=1080)]))
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    assert runtime.sender.sent == [[100]]


async def test_a_post_with_no_video_above_the_floor_is_skipped_as_a_whole(db, settings):
    await _seed(db, count=2, grouped=42, filter_json={"min_video_short_side": 1080})
    runtime = _make_runtime(
        db, settings, client=FakeClient([_video(100, width=1280, height=720), _message(101)])
    )
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    ids = [d.id for d in claimed["deliveries"]]
    assert len(ids) == 2, "the album is claimed as one group"
    await worker._process(claimed)

    async with db.read() as session:
        for delivery_id in ids:
            row = await session.get(Delivery, delivery_id)
            # The second item is not sent alone: the caption sits on the cover photo of
            # a post whose videos are all below the floor.
            assert row.status == D_SKIPPED
            assert row.error.startswith("FILTERED: ")
    assert runtime.sender.sent == []


async def test_a_post_keeps_its_other_items_when_a_video_clears_the_floor(db, settings):
    await _seed(db, count=3, grouped=42, filter_json={"min_video_short_side": 1080})
    runtime = _make_runtime(
        db,
        settings,
        client=FakeClient(
            [
                _video(100, width=1920, height=1080),
                _video(101, width=1280, height=720),
                _message(102),
            ]
        ),
    )
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    ids = {d.src_msg_id: d.id for d in claimed["deliveries"]}
    await worker._process(claimed)

    async with db.read() as session:
        assert (await session.get(Delivery, ids[100])).status == D_SENT
        assert (await session.get(Delivery, ids[101])).status == D_SKIPPED
        assert (await session.get(Delivery, ids[102])).status == D_SENT
    assert runtime.sender.sent == [[100, 102]], "only the 720p teaser goes"


async def test_a_dead_file_gets_a_short_budget(db, settings):
    """MediaEmptyError means the file is gone: three tries, not eight.

    Retrying re-downloads from zero. One album in production burned 17 GB over nine
    attempts and held its rule's only worker for most of a day.
    """
    await _seed(db)
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    worker = DeliveryWorker(runtime, 555)
    claimed = await worker._claim()
    claimed["deliveries"][0].attempts = 2

    await worker._fail(claimed, SendFailure("MEDIA_EMPTY", "媒体已失效或不可访问", retryable=True))

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
        assert row.status == D_FAILED
        assert row.attempts == 3


async def test_a_transient_failure_keeps_the_full_budget(db, settings):
    """Only the codes that mean "the file is gone" get the short budget."""
    await _seed(db)
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    worker = DeliveryWorker(runtime, 555)
    claimed = await worker._claim()
    claimed["deliveries"][0].attempts = 2

    await worker._fail(claimed, SendFailure("NETWORK", "connection reset", retryable=True))

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
        assert row.status == D_PENDING
        assert row.attempts == 3


async def _queue_row(db, ids, msg_id: int, origin: str) -> None:
    async with db.write() as session:
        session.add(
            Delivery(
                route_id=ids["route"],
                source_id=ids["source"],
                src_channel_id=111,
                src_msg_id=msg_id,
                strategy="forward",
                status=D_PENDING,
                origin=origin,
                attempts=0,
                next_attempt_at=now(),
                dst_channel_id=555,
                received_at=now(),
            )
        )


async def test_a_backfill_row_waits_behind_a_live_post(db, settings):
    """A channel's last few hundred messages must not hold up what arrives now.

    The queue is ordered by id, and a backfill writes its rows in bulk, so every row
    created after it sits behind the whole batch: one 500-message backfill delayed
    real time by an hour. Backfill is the only kind of work that can wait.
    """
    ids = await _seed(db, count=0)
    for offset in range(3):
        await _queue_row(db, ids, 50 + offset, "backfill")
    await _queue_row(db, ids, 200, "live")

    runtime = _make_runtime(db, settings, client=FakeClient([_message(200)]))
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()

    assert [row.src_msg_id for row in claimed["deliveries"]] == [200]


async def test_a_catch_up_row_keeps_its_place_beside_a_live_post(db, settings):
    """Live and catch-up share one class: a channel must keep the order it was read in.

    Demoting catch-up too would let a live post jump over the message the compensation
    pass had just queued, and the destination would show the channel out of sequence.
    """
    ids = await _seed(db, count=0)
    await _queue_row(db, ids, 100, "catchup")
    await _queue_row(db, ids, 101, "live")

    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()

    assert [row.src_msg_id for row in claimed["deliveries"]] == [100]


async def test_a_backfill_still_runs_when_nothing_else_is_pending(db, settings):
    ids = await _seed(db, count=0)
    await _queue_row(db, ids, 50, "backfill")

    runtime = _make_runtime(db, settings, client=FakeClient([_message(50)]))
    worker = DeliveryWorker(runtime, 555)

    assert await worker._head_is_thread() is False, "the peek must agree with the claim"

    claimed = await worker._claim()

    assert [row.src_msg_id for row in claimed["deliveries"]] == [50]


class SlowSender(FakeSender):
    """A send that takes a measurable amount of wall clock."""

    async def send(self, **kwargs):
        await asyncio.sleep(0.05)
        return await super().send(**kwargs)


async def test_a_retry_keeps_the_first_claim_stamp(db, settings):
    """started_at is rewritten on every attempt; the queue wait must survive that."""
    await _seed(db)
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    worker = DeliveryWorker(runtime, 555)

    first = await worker._claim()
    assert first is not None
    async with db.read() as session:
        row = await session.get(Delivery, first["deliveries"][0].id)
        stamp = row.first_claim_at
        assert stamp is not None
    async with db.write() as session:
        row = await session.get(Delivery, first["deliveries"][0].id)
        row.status = D_PENDING
    await asyncio.sleep(0.01)

    second = await worker._claim()
    assert second is not None
    async with db.read() as session:
        row = await session.get(Delivery, second["deliveries"][0].id)
        assert row.first_claim_at == stamp, "a retry must not restart the queue wait"
        assert row.started_at is not None and row.started_at >= stamp


async def test_the_attempt_time_is_charged_to_the_row(db, settings):
    """busy_ms is the send itself, so bytes / busy_ms is a real throughput."""
    await _seed(db)
    runtime = _make_runtime(db, settings, sender=SlowSender(), client=FakeClient([_message(100)]))
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    assert claimed is not None
    await worker._handle(claimed)

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
        assert row.status == D_SENT
        assert row.busy_ms >= 40, f"the 50 ms send should be charged, got {row.busy_ms}"

class LedgerThreadSender(FakeSender):
    """Hands the ids of each batch to the cursor callback, like the real sender."""

    def __init__(self, fail_after: int | None = None) -> None:
        super().__init__()
        self.fail_after = fail_after

    async def send_thread(self, *, thread, on_chunk=None, **kwargs):
        self.threads.append(dict(thread))
        batches = [(1, 901, True, [5100]), (2, 902, False, [5101])]
        for index, (done, msg_id, is_post, ids) in enumerate(batches):
            if self.fail_after is not None and index >= self.fail_after:
                raise SendFailure("NETWORK", "link down", True)
            if on_chunk is not None:
                await on_chunk(done, [_message(msg_id)], is_post, ids)
        self.last_strategy = "copy"
        return [5102]


async def _drain(worker: DeliveryWorker, seconds: float = 0.4) -> None:
    worker.start()
    try:
        await asyncio.sleep(seconds)
    finally:
        await worker.stop()


async def test_a_thread_records_the_ids_of_every_batch(db, settings):
    ids = await _seed(db, count=1)
    await _make_threads(db, 1)
    sender = LedgerThreadSender()
    tuned = settings.model_copy(update={"thread_recheck_seconds": 0})
    runtime = _make_runtime(db, tuned, sender=sender, client=FakeClient([_message(100)]))
    await _drain(DeliveryWorker(runtime, 555, route_id=ids["route"]))
    async with db.read() as session:
        row = (await session.scalars(select(Delivery))).first()
    assert row.status == D_SENT
    assert row.dst_msg_ids == [5100, 5101, 5102]


async def test_an_interrupted_thread_keeps_the_ids_it_already_sent(db, settings):
    """A deploy in the middle of a thread must not erase what already went out."""
    ids = await _seed(db, count=1)
    await _make_threads(db, 1)
    sender = LedgerThreadSender(fail_after=1)
    tuned = settings.model_copy(update={"thread_recheck_seconds": 0})
    runtime = _make_runtime(db, tuned, sender=sender, client=FakeClient([_message(100)]))
    await _drain(DeliveryWorker(runtime, 555, route_id=ids["route"]))
    async with db.read() as session:
        row = (await session.scalars(select(Delivery))).first()
    assert row.status == D_PENDING
    assert row.dst_msg_ids == [5100]

    async with db.write() as session:
        again = await session.get(Delivery, row.id)
        again.next_attempt_at = now()
    sender.fail_after = None
    await _drain(DeliveryWorker(runtime, 555, route_id=ids["route"]))
    async with db.read() as session:
        row = await session.get(Delivery, row.id)
    assert row.status == D_SENT
    assert row.dst_msg_ids == [5100, 5101, 5102]

async def test_a_delivery_takes_the_history_slot_before_it_reads(db, settings):
    """One GetMessages per row, and a backfill queues them by the hundred."""
    await _seed(db)
    order: list[str] = []

    class CountingClient(FakeClient):
        async def get_messages(self, peer, ids):
            order.append("get")
            return await super().get_messages(peer, ids)

    runtime = _make_runtime(db, settings, client=CountingClient([_message(100)]))

    async def pace() -> None:
        order.append("pace")

    runtime.pace_history = pace
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    assert order == ["pace", "get"]


async def test_a_row_waiting_its_turn_keeps_reporting_in(db, settings, monkeypatch):
    """A thread can hold its channel for hours; the rows behind it must not look stuck."""
    ids = await _seed(db)
    runtime = _make_runtime(db, settings)
    worker = DeliveryWorker(runtime, 555, route_id=ids["route"])
    stale = datetime(2026, 1, 1)
    async with db.write() as session:
        row = await session.get(Delivery, 1)
        row.updated_at = stale
    monkeypatch.setattr(worker_module, "TURN_HEARTBEAT", 0.05)
    lock = asyncio.Lock()
    await lock.acquire()
    task = asyncio.create_task(worker._wait_turn(lock, [row]))
    await asyncio.sleep(0.2)
    assert not task.done()
    async with db.read() as session:
        fresh = await session.get(Delivery, 1)
    assert fresh.updated_at > stale
    lock.release()
    await asyncio.wait_for(task, 1.0)



async def test_a_late_look_is_dropped_when_another_post_went_out_first(db, settings):
    """Appending late comments now would put them behind a different post."""
    await _seed(db)
    async with db.write() as session:
        head = (await session.scalars(select(Delivery).order_by(Delivery.src_msg_id))).first()
        head.thread_json = {"root": 100, "album": [100], "done": 3, "posted": True, "checks": 1}
        head.dst_msg_ids = [40, 41]
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    runtime.last_sent = {555: 90}
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
    assert row.status == D_SENT
    assert runtime.sender.threads == [], "the late comments stay out"


async def test_a_late_look_still_runs_while_its_post_is_the_tail(db, settings):
    """Nothing went out after this post, so its late comments still belong to it."""
    await _seed(db)
    async with db.write() as session:
        head = (await session.scalars(select(Delivery).order_by(Delivery.src_msg_id))).first()
        head.thread_json = {"root": 100, "album": [100], "done": 3, "posted": True, "checks": 1}
        head.dst_msg_ids = [40, 41]
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    runtime.last_sent = {555: 41}
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    assert runtime.sender.threads, "the second look still reads the thread"



class _SettledSender(FakeSender):
    async def send_thread(self, *, thread, on_chunk=None, **kwargs):
        thread["settled"] = True
        if on_chunk is not None:
            await on_chunk(1, [_message(900)], True)
        self.last_strategy = "copy"
        return [8000]


async def test_the_settled_flag_reaches_the_row(db, settings):
    """Kept only in memory, the worker re-schedules the look it was told to skip."""
    await _seed(db)
    async with db.write() as session:
        head = (await session.scalars(select(Delivery).order_by(Delivery.src_msg_id))).first()
        head.thread_json = {"root": 100, "album": [100], "done": 0}
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]), sender=_SettledSender())
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
    assert row.status == D_SENT
    assert (row.thread_json or {}).get("settled") is True
    assert "checks" not in (row.thread_json or {}), "a settled thread is not looked at again"



async def test_a_keyword_added_after_enqueue_stops_the_queued_row(db, settings):
    """Tightening a rule must reach the rows already waiting, not only new posts."""
    await _seed(db, filter_json={"blocked_keywords": ["m100"]})
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
    assert row.status == D_SKIPPED
    assert row.error == "FILTERED: 命中屏蔽词「m100」"
    assert runtime.sender.sent == []


async def test_an_ad_rule_added_after_enqueue_stops_the_queued_row(db, settings):
    await _seed(db, filter_json={"block_ads": True})
    message = _message(100)
    message.message = "点击下载 加速器 一键开启 稳定高速 https://example.com/download"
    runtime = _make_runtime(db, settings, client=FakeClient([message]))
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    await worker._process(claimed)

    async with db.read() as session:
        row = await session.get(Delivery, claimed["deliveries"][0].id)
    assert row.status == D_SKIPPED
    assert (row.error or "").startswith("AD: ")
    assert runtime.sender.sent == []


async def test_a_media_type_added_after_enqueue_stops_the_queued_row(db, settings):
    await _seed(db, filter_json={"media_types": ["video"]})
    runtime = _make_runtime(db, settings, client=FakeClient([_message(100)]))
    worker = DeliveryWorker(runtime, 555)

    claimed = await worker._claim()
    row_id = claimed["deliveries"][0].id
    await worker._process(claimed)

    async with db.read() as session:
        row = await session.get(Delivery, row_id)
    assert row.status == D_SKIPPED
    assert "媒体类型 text 不在允许列表" in (row.error or "")
    assert runtime.sender.sent == []
