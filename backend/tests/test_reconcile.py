"""Destination audit: compare a channel with the delivery ledger."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

from app.api.routes_destinations import audit_destination
from app.db.models import D_SENDING, D_SENT, Account, Delivery, Destination, Route, Source
from app.telegram import reconcile
from app.utils import now


class FakeClient:
    """Only the two calls the audit makes; it records the scan window."""

    def __init__(self, ids: list[int]) -> None:
        self.ids = list(ids)
        self.limits: list[int] = []

    async def get_entity(self, peer):
        return peer

    async def get_messages(self, peer, limit: int = 100):
        self.limits.append(limit)
        return [SimpleNamespace(id=value) for value in self.ids]


async def _seed(
    db, recorded: list[list[int]], *, age_days: float = 0.0, status: str = D_SENT
) -> None:
    """One destination holding `recorded`, one row per entry."""
    async with db.write() as session:
        session.add(Account(id=1, phone="+100", status="online"))
        await session.flush()
        session.add(Source(id=1, account_id=1, channel_id=111, title="源", baselined=True))
        session.add(
            Destination(id=1, account_id=1, channel_id=222, access_hash=9, title="目标频道")
        )
        await session.flush()
        session.add(Route(id=1, account_id=1, source_id=1, destination_id=1, mode="forward"))
        await session.flush()
        for index, ids in enumerate(recorded, start=1):
            session.add(
                Delivery(
                    route_id=1,
                    source_id=1,
                    src_channel_id=111,
                    src_msg_id=index,
                    strategy="forward",
                    status=status,
                    origin="live",
                    dst_channel_id=222,
                    dst_msg_ids=ids,
                    received_at=now(),
                    sent_at=now() - timedelta(days=age_days),
                )
            )


async def test_an_unrecorded_message_in_the_channel_is_flagged(db):
    await _seed(db, [[10], [11]])
    client = FakeClient([10, 11, 12])
    result = await reconcile.audit(client, db, 222, {"baseline": 11})
    assert result["foreign"] == [12]
    assert result["foreign_count"] == 1
    assert result["missing"] == []
    assert client.limits == [reconcile.AUDIT_SCAN]


async def test_a_recorded_message_that_is_gone_is_flagged(db):
    await _seed(db, [[10], [11], [12]])
    result = await reconcile.audit(FakeClient([10, 12]), db, 222, {"baseline": 12})
    assert result["missing"] == [11]
    assert result["missing_count"] == 1
    assert result["foreign"] == []


async def test_the_first_audit_takes_the_current_head_as_its_baseline(db):
    await _seed(db, [[10]])
    result = await reconcile.audit(FakeClient([10, 11, 12]), db, 222, None)
    assert result["baseline"] == 12
    assert result["foreign"] == []


async def test_ids_outside_the_scan_window_are_not_called_missing(db):
    await _seed(db, [[5], [11]])
    result = await reconcile.audit(FakeClient([10, 11]), db, 222, {"baseline": 11})
    assert result["missing"] == []


async def test_history_below_the_baseline_is_never_called_unrecorded(db):
    await _seed(db, [])
    result = await reconcile.audit(FakeClient([10, 11, 12]), db, 222, {"baseline": 20})
    assert result["foreign"] == []
    assert result["baseline"] == 20


async def test_a_missing_id_beyond_the_kept_sample_still_counts(db):
    await _seed(db, [[i] for i in range(1, 61)])
    seen = [i for i in range(1, 61) if i not in (5, 7)]
    result = await reconcile.audit(FakeClient(seen), db, 222, {"baseline": 60})
    assert result["missing_count"] == 2
    assert result["missing"] == [5, 7]

async def test_a_claim_above_the_head_is_a_message_that_is_gone(db):
    # The newest message of a channel is the one a newest-first scan cannot judge
    # against: the row claims 11, the channel ends at 10, so 11 was deleted (or never
    # landed) and the old upper bound hid exactly that case.
    await _seed(db, [[10], [11]])
    result = await reconcile.audit(FakeClient([10]), db, 222, {"baseline": 10})
    assert result["missing"] == [11]
    assert result["missing_count"] == 1


async def test_a_claim_from_weeks_ago_still_counts_as_recorded(db):
    # A quiet channel keeps old messages inside the newest hundred for weeks: once
    # their sent_at fell out of a seven-day window they used to be reported as
    # unrecorded every hour, forever.
    await _seed(db, [[10]], age_days=30)
    result = await reconcile.audit(FakeClient([10]), db, 222, {"baseline": 5, "newest": 5})
    assert result["foreign"] == []
    assert result["missing"] == []


async def test_only_what_appeared_since_the_last_audit_can_be_unrecorded(db):
    await _seed(db, [[10], [11]])
    quiet = await reconcile.audit(FakeClient([10, 11]), db, 222, {"baseline": 5, "newest": 11})
    assert quiet["foreign"] == []
    late = await reconcile.audit(FakeClient([10, 11, 12]), db, 222, {"baseline": 5, "newest": 11})
    assert late["foreign"] == [12]


async def test_an_empty_channel_is_not_a_wall_of_missing(db):
    await _seed(db, [[10], [11]])
    result = await reconcile.audit(FakeClient([]), db, 222, {"baseline": 11})
    assert result["missing"] == []
    assert result["missing_count"] == 0
    assert result["scanned"] == 0

async def test_a_send_in_flight_is_not_called_unrecorded(db):
    # Message ids reach the row when a part settles: while a send is running the
    # channel holds messages the ledger cannot know about yet.
    await _seed(db, [[10], [11]])
    result = await reconcile.audit(
        FakeClient([10, 11, 12]), db, 222, {"baseline": 11}, busy=True
    )
    assert result["foreign"] == []
    assert result["busy"] is True


async def test_above_the_ledger_is_flagged_once_nothing_is_sending(db):
    await _seed(db, [[10], [11]])
    result = await reconcile.audit(
        FakeClient([10, 11, 12]), db, 222, {"baseline": 11}, busy=False
    )
    assert result["foreign"] == [12]
    assert result["busy"] is False


async def test_the_manual_audit_knows_a_send_is_in_flight(db):
    # The button must still run on a busy channel -- that is the one worth watching --
    # but it has to pass the flag on instead of calling the newest messages missing
    # from the ledger when they are simply on their way out.
    await _seed(db, [[10], [11]])
    async with db.write() as session:
        session.add(
            Delivery(
                route_id=1,
                source_id=1,
                src_channel_id=111,
                src_msg_id=3,
                strategy="forward",
                status=D_SENDING,
                origin="live",
                dst_channel_id=222,
                received_at=now(),
            )
        )
    client = FakeClient([10, 11, 12])
    runtimes = SimpleNamespace(get=lambda _account_id: SimpleNamespace(client=client))
    result = await audit_destination(1, db=db, runtimes=runtimes, _user=None)
    assert result["busy"] is True
    assert result["foreign"] == []

async def test_a_busy_channel_still_reports_a_deleted_message(db):
    # Deletion is not a timing question: an id the ledger claims and the channel no
    # longer holds is gone, busy or not.
    await _seed(db, [[10], [11]])
    result = await reconcile.audit(FakeClient([10]), db, 222, {"baseline": 11}, busy=True)
    assert result["missing"] == [11]
    assert result["busy"] is True


async def test_a_row_still_in_flight_still_knows_what_it_put_there(db):
    # A restart puts an interrupted thread back to pending, but the ids its finished
    # batches wrote stay on the row. Reading only sent rows made those seventeen
    # messages look unrecorded on every audit until the thread finished.
    await _seed(db, [[10], [11]], status=D_SENDING)
    result = await reconcile.audit(FakeClient([10, 11]), db, 222, {"baseline": 11})
    assert result["foreign"] == []
    assert result["missing"] == []
