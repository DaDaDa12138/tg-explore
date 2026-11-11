"""Multi-account isolation: separate temp dirs, queues, ceilings and titles.

The product is single-user but not single-account: a Premium account is about to
join the regular one, and everything that is per account has to stay apart.
"""
from __future__ import annotations

import asyncio
import os
import time
import types as pytypes

import pytest
from app.api.routes_stats import list_deliveries, stats
from app.db.models import (
    D_PENDING,
    D_SENDING,
    D_SENT,
    PREMIUM_UPLOAD_BYTES,
    REGULAR_UPLOAD_BYTES,
    Account,
    Delivery,
    Destination,
    Route,
    Source,
)
from app.pipeline.deliver import Sender
from app.queue.worker import reset_stuck
from app.telegram.runtime import AccountRuntime
from app.utils import now
from sqlalchemy import select


async def _seed(db, *, accounts=2):
    async with db.write() as session:
        for index in range(1, accounts + 1):
            session.add(Account(id=index, phone=f"+1000000000{index}", status="online"))
        # Both accounts watch the very same channel: ids alone are ambiguous.
        for index in range(1, accounts + 1):
            session.add(Source(id=index, account_id=index, channel_id=111, title=f"来源{index}", baselined=True))
            session.add(
                Destination(id=index, account_id=index, channel_id=500, title=f"目标{index}", can_post=True)
            )
            session.add(
                Route(id=index, account_id=index, source_id=index, destination_id=index, mode="forward", enabled=True)
            )


def _runtime(settings, db, account_id=1):
    return AccountRuntime(settings=settings, db=db, box=None, bus=None, account_id=account_id)


# --- temp directories ------------------------------------------------------
async def test_each_account_gets_its_own_temp_directory(settings, db):
    await _seed(db)
    first, second = _runtime(settings, db, 1), _runtime(settings, db, 2)
    assert first.media_dir == settings.media_dir / "1"
    assert first.media_dir != second.media_dir


async def test_start_up_sweep_never_touches_another_account(settings, db):
    await _seed(db)
    first, second = _runtime(settings, db, 1), _runtime(settings, db, 2)
    first.media_dir.mkdir(parents=True)
    busy = first.media_dir / "uploading.mp4"
    busy.write_bytes(b"x" * 10)
    second.media_dir.mkdir(parents=True)
    stale = second.media_dir / "leftover.mp4"
    stale.write_bytes(b"y" * 10)
    # A fresh file may be the half of a download the next attempt resumes, so only
    # one nobody has touched for a day counts as a leftover.
    resuming = second.media_dir / "resuming.mp4"
    resuming.write_bytes(b"z" * 10)
    past = time.time() - 48 * 3600
    os.utime(stale, (past, past))

    second._clean_temp()

    assert busy.exists(), "a second account must not delete files the first one is uploading"
    assert not stale.exists()
    assert resuming.exists()


# --- queues ----------------------------------------------------------------
async def test_reset_stuck_only_touches_its_own_account(db):
    await _seed(db)
    async with db.write() as session:
        for index in (1, 2):
            session.add(
                Delivery(
                    route_id=index,
                    src_channel_id=111,
                    src_msg_id=10 + index,
                    dst_channel_id=500,
                    status=D_SENDING,
                    next_attempt_at=now(),
                )
            )
    moved = await reset_stuck(db, 1)
    assert moved == 1
    async with db.read() as session:
        rows = {row.route_id: row.status for row in (await session.scalars(select(Delivery))).all()}
    assert rows == {1: D_PENDING, 2: D_SENDING}


async def test_workers_of_two_accounts_do_not_steal_each_other(db):
    from app.queue.worker import DeliveryWorker

    await _seed(db)
    async with db.write() as session:
        for index in (1, 2):
            session.add(
                Delivery(
                    route_id=index,
                    src_channel_id=111,
                    src_msg_id=100 + index,
                    dst_channel_id=500,
                    status=D_PENDING,
                    next_attempt_at=now(),
                )
            )

    class FakeRuntime:
        client = None
        sender = None
        limiter = None
        account_id = 1
        max_upload_bytes = REGULAR_UPLOAD_BYTES

        def __init__(self, db):
            self.db = db
            self.woken = 0

        def wake_workers(self):
            self.woken += 1

    first = DeliveryWorker(FakeRuntime(db), 500, route_id=1)
    claimed = await first._claim()
    assert claimed is not None and claimed["deliveries"][0].route_id == 1
    # The other account's row is still waiting for its own worker.
    assert await first._claim() is None


# --- upload ceilings -------------------------------------------------------
def test_the_upload_ceiling_follows_premium(settings):
    regular = Account(phone="+1", is_premium=False)
    premium = Account(phone="+2", is_premium=True)
    assert regular.max_upload_bytes == REGULAR_UPLOAD_BYTES
    assert premium.max_upload_bytes == PREMIUM_UPLOAD_BYTES
    assert REGULAR_UPLOAD_BYTES == 2000 * 1024 * 1024
    assert PREMIUM_UPLOAD_BYTES == 4000 * 1024 * 1024


def test_a_premium_sender_accepts_a_file_a_regular_one_refuses(tmp_path):
    class Client:
        async def download_media(self, *args, **kwargs):  # pragma: no cover - never reached
            raise AssertionError("must be rejected before downloading")

    heavy = pytypes.SimpleNamespace(
        id=1,
        media=pytypes.SimpleNamespace(),
        document=pytypes.SimpleNamespace(size=REGULAR_UPLOAD_BYTES + 1),
        message="big",
        entities=None,
        grouped_id=None,
    )
    # The regular sender refuses it up front instead of burning bandwidth.
    with pytest.raises(Exception) as info:
        Sender(Client(), tmp_path)._reject_oversized(heavy)
    assert "TOO_BIG" in str(info.value)

    # The Premium one lets it through: 2 GB + 1 byte is fine under a 4 GB ceiling.
    Sender(Client(), tmp_path, max_upload_bytes=PREMIUM_UPLOAD_BYTES)._reject_oversized(heavy)


def test_sender_defaults_to_the_regular_ceiling(tmp_path):
    class Client:
        pass

    assert Sender(Client(), tmp_path).max_upload_bytes == REGULAR_UPLOAD_BYTES


# --- profile refresh -------------------------------------------------------
class _Me:
    def __init__(self, premium):
        self.id = 4242
        self.username = "allen"
        self.first_name = "Allen"
        self.last_name = None
        self.premium = premium
        self.premium_until = None


class _ProfileClient:
    def __init__(self, premium):
        self.premium = premium

    async def get_me(self):
        return _Me(self.premium)

    def is_connected(self):
        return True


async def test_refresh_profile_learns_premium_and_raises_the_ceiling(settings, db):
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.sender = Sender(_ProfileClient(premium=False), settings.media_dir)
    runtime.client = _ProfileClient(premium=True)

    await runtime._refresh_profile()

    assert runtime.max_upload_bytes == PREMIUM_UPLOAD_BYTES
    assert runtime.sender.max_upload_bytes == PREMIUM_UPLOAD_BYTES
    async with db.read() as session:
        account = await session.get(Account, 1)
    assert account.is_premium is True
    assert account.tg_user_id == 4242
    assert account.username == "allen"


async def test_refresh_profile_lowers_the_ceiling_when_premium_lapses(settings, db):
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.max_upload_bytes = PREMIUM_UPLOAD_BYTES
    runtime.client = _ProfileClient(premium=False)

    await runtime._refresh_profile()

    assert runtime.max_upload_bytes == REGULAR_UPLOAD_BYTES
    async with db.read() as session:
        account = await session.get(Account, 1)
    assert account.is_premium is False

# --- API isolation ---------------------------------------------------------
async def _deliveries(db):
    async with db.write() as session:
        for index in (1, 2):
            session.add(
                Delivery(
                    route_id=index,
                    source_id=index,
                    src_channel_id=111,
                    src_msg_id=200 + index,
                    dst_channel_id=500,
                    status=D_SENT,
                    strategy="forward",
                    origin="live",
                    attempts=1,
                )
            )


async def test_deliveries_list_can_be_scoped_to_one_account(db):
    await _seed(db)
    await _deliveries(db)
    body = await list_deliveries(
        status_filter=None,
        route_id=None,
        destination_id=None,
        origin=None,
        q=None,
        before_id=None,
        account_id=2,
        limit=10,
        db=db,
        _user=None,
    )
    assert [row["route_id"] for row in body["items"]] == [2]
    assert body["items"][0]["account_id"] == 2


async def test_two_accounts_watching_one_channel_keep_their_own_names(db):
    """Both accounts see channel 111, but each shows its own title."""
    await _seed(db)
    await _deliveries(db)
    body = await list_deliveries(
        status_filter=None,
        route_id=None,
        destination_id=None,
        origin=None,
        q=None,
        before_id=None,
        limit=10,
        db=db,
        _user=None,
    )
    titles = {row["route_id"]: (row["source_title"], row["destination_title"]) for row in body["items"]}
    assert titles[1] == ("来源1", "目标1")
    assert titles[2] == ("来源2", "目标2")


async def test_stats_keeps_destinations_apart_per_account(db):
    await _seed(db)
    await _deliveries(db)
    body = await stats(account_id=None, db=db, _user=None)
    buckets = {(row["account_id"], row["channel_id"]): row for row in body["per_destination"]}
    assert buckets[(1, 500)]["title"] == "目标1"
    assert buckets[(2, 500)]["title"] == "目标2"
    assert buckets[(1, 500)]["sent"] == 1 and buckets[(2, 500)]["sent"] == 1


async def test_stats_can_be_scoped_to_one_account(db):
    await _seed(db)
    await _deliveries(db)
    body = await stats(account_id=2, db=db, _user=None)
    assert body["queue"]["sent"] == 1
    assert [row["account_id"] for row in body["per_destination"]] == [2]


async def test_search_does_not_leak_across_accounts(db):
    await _seed(db)
    await _deliveries(db)
    body = await list_deliveries(
        status_filter=None,
        route_id=None,
        destination_id=None,
        origin=None,
        q="来源2",
        before_id=None,
        account_id=1,
        limit=10,
        db=db,
        _user=None,
    )
    # Account 1 has no channel titled 来源2, so nothing of account 2 may show up.
    assert body["items"] == []


# --- lifecycle ------------------------------------------------------------
async def test_removing_one_account_takes_only_its_own_data(db):
    """A removed account must not leave rows that keep posting on its behalf."""
    await _seed(db)
    await _deliveries(db)
    async with db.write() as session:
        account = await session.get(Account, 2)
        await session.delete(account)

    async with db.read() as session:
        assert await session.get(Account, 1) is not None
        assert [row.id for row in (await session.scalars(select(Source))).all()] == [1]
        assert [row.id for row in (await session.scalars(select(Destination))).all()] == [1]
        assert [row.id for row in (await session.scalars(select(Route))).all()] == [1]
        assert [row.route_id for row in (await session.scalars(select(Delivery))).all()] == [1]


async def test_logging_in_again_with_another_phone_keeps_the_same_row(db):
    """A QR login reports the phone without a "+"; that must not create a twin.

    The bug this pins down: the row was looked up by phone, the QR phone did not
    match, a second row was inserted for the same Telegram user, and deleting the
    stale row cascaded away every folder, source, route and delivery of it.
    """
    from app.api.routes_accounts import _persist
    from app.security.crypto import SecretBox

    await _seed(db)
    box = SecretBox("unit-test-secret")
    async with db.write() as session:
        (await session.get(Account, 1)).tg_user_id = 4242

    account = await _persist(
        db, box, {"phone": "10000000001", "session": "qr-session", "tg_user_id": 4242, "username": "allen"}
    )

    assert account.id == 1
    async with db.read() as session:
        rows = (await session.scalars(select(Account))).all()
        assert [row.id for row in rows] == [1, 2]
        assert rows[0].phone == "10000000001"
        # The whole configuration is still attached to that row.
        assert (await session.scalars(select(Source).where(Source.account_id == 1))).all() != []
        assert (await session.scalars(select(Route).where(Route.account_id == 1))).all() != []
    assert box.decrypt(account.session_enc) == "qr-session"


async def test_a_phone_that_belongs_to_another_row_is_refused(db):
    from app.api.routes_accounts import _persist
    from app.security.crypto import SecretBox
    from fastapi import HTTPException

    await _seed(db)
    box = SecretBox("unit-test-secret")
    async with db.write() as session:
        (await session.get(Account, 1)).tg_user_id = 4242
    # Account 2 already owns +10000000002; logging account 1 in with it would
    # silently merge two Telegram users into one row.
    with pytest.raises(HTTPException) as info:
        await _persist(db, box, {"phone": "+10000000002", "session": "x", "tg_user_id": 4242})
    assert info.value.status_code == 409
    assert "已经属于另一个账号" in str(info.value.detail)


async def test_the_same_phone_logs_in_again_and_updates_the_session(db):
    from app.api.routes_accounts import _persist
    from app.security.crypto import SecretBox

    await _seed(db)
    box = SecretBox("unit-test-secret")
    payload = {"phone": "+10000000001", "session": "fresh-session", "tg_user_id": 4242}
    account = await _persist(db, box, payload)
    assert account.id == 1
    async with db.read() as session:
        row = await session.get(Account, 1)
    assert box.decrypt(row.session_enc) == "fresh-session"

# --- transfer budget -------------------------------------------------------
def test_a_free_account_keeps_the_conservative_budget(settings):
    assert settings.transfer_profile(False) == (
        settings.upload_streams,
        settings.download_streams,
        settings.download_gate,
    )


def test_a_premium_account_gets_the_wide_budget(settings):
    assert settings.transfer_profile(True) == (
        settings.premium_upload_streams,
        settings.premium_download_streams,
        settings.premium_download_gate,
    )
    # A Premium account measured 13-27 MB/s down and 21.7 MB/s up on 16 streams;
    # keeping the free budget would leave most of the line unused.
    assert settings.premium_download_gate > settings.download_gate


# --- concurrency budget ----------------------------------------------------
def test_a_free_account_keeps_the_conservative_concurrency(settings):
    assert settings.concurrency_profile(False) == (
        settings.worker_concurrency,
        settings.thread_concurrency,
    )


def test_a_premium_account_gets_its_own_wider_concurrency(settings):
    assert settings.concurrency_profile(True) == (
        settings.premium_worker_concurrency,
        settings.premium_thread_concurrency,
    )
    # Telegram meters accounts separately: a busy Premium account must not spend
    # the free account's budget, so the two profiles have to differ.
    assert settings.premium_worker_concurrency > settings.worker_concurrency
    # Threads are deliberately not widened for Premium: five comment threads at once
    # is what collapsed its download rate to the floor, and the fix was structural.
    assert settings.premium_thread_concurrency >= settings.thread_concurrency


async def test_refresh_profile_widens_only_that_accounts_concurrency(settings, db):
    await _seed(db)
    free = _runtime(settings, db, 1)
    free.send_slots, free.thread_slots = settings.concurrency_profile(False)
    free.send_semaphore = asyncio.Semaphore(free.send_slots)
    premium = _runtime(settings, db, 2)
    premium.send_slots, premium.thread_slots = settings.concurrency_profile(False)
    premium.send_semaphore = asyncio.Semaphore(premium.send_slots)
    premium.sender = Sender(_ProfileClient(premium=True), settings.media_dir)
    premium.client = _ProfileClient(premium=True)

    await premium._refresh_profile()

    assert premium.send_slots == settings.premium_worker_concurrency
    assert premium.thread_slots == settings.premium_thread_concurrency
    # The other account keeps its own, narrower budget.
    assert free.send_slots == settings.worker_concurrency
    assert free.thread_slots == settings.thread_concurrency


async def test_refresh_profile_widens_the_transfer_budget(settings, db):
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.sender = Sender(_ProfileClient(premium=False), settings.media_dir)
    before = runtime.sender.download_streams
    runtime.client = _ProfileClient(premium=True)

    await runtime._refresh_profile()

    assert runtime.is_premium is True
    assert runtime.sender.download_streams == settings.premium_download_streams
    assert runtime.sender.upload_streams == settings.premium_upload_streams
    assert runtime.sender.download_streams > before


async def test_refresh_profile_keeps_the_gate_when_nothing_changed(settings, db):
    await _seed(db)
    runtime = _runtime(settings, db)
    runtime.is_premium = True
    runtime.sender = Sender(_ProfileClient(premium=False), settings.media_dir)
    gate = runtime.sender.download_gate
    runtime.client = _ProfileClient(premium=True)

    await runtime._refresh_profile()

    assert runtime.sender.download_gate is gate

