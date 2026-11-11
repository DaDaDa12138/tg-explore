"""The dashboard's recent list must speak in channel names, not message ids."""
from __future__ import annotations

from datetime import timedelta

from app.api.routes_stats import list_deliveries, stats
from app.db.models import D_SENT, Account, Delivery, Destination, Route, Source
from app.utils import now


async def _seed(db):
    async with db.write() as session:
        session.add(Account(phone="+10000000001"))
    async with db.write() as session:
        session.add(Source(account_id=1, channel_id=555, title="源频道"))
        session.add(Destination(account_id=1, channel_id=777, title="目标频道", username="destchan"))
        session.add(Route(account_id=1, destination_id=1, mode="forward"))
    async with db.write() as session:
        session.add(
            Delivery(
                route_id=1,
                source_id=1,
                src_channel_id=555,
                src_msg_id=42,
                dst_channel_id=777,
                status=D_SENT,
                strategy="forward",
                origin="live",
                attempts=1,
            )
        )


async def test_stats_recent_uses_channel_names(db):
    await _seed(db)
    body = await stats(account_id=1, db=db, _user=None)
    row = body["recent"][0]
    assert row["source_title"] == "源频道"
    assert row["destination_title"] == "目标频道"
    # The list still shows names, but the ids travel with the row so the detail
    # drawer can link to the source post and ask for its thumbnail.
    assert row["src_msg_id"] == 42


async def test_deliveries_endpoint_uses_channel_names(db):
    await _seed(db)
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
    assert body["has_more"] is False
    assert body["items"][0]["destination_username"] == "destchan"
    assert body["items"][0]["src_channel_id"] == 555
    assert body["items"][0]["dst_msg_ids"] == []
    assert body["items"][0]["thread_progress"] is None


async def test_a_comment_thread_reports_how_far_it_got(db):
    await _seed(db)
    async with db.write() as session:
        session.add(
            Delivery(
                route_id=1,
                source_id=1,
                src_channel_id=555,
                src_msg_id=99,
                dst_channel_id=777,
                status=D_SENT,
                strategy="copy",
                origin="live",
                attempts=0,
                media_kind="album",
                thread_json={"root": 99, "posted": True, "upto": 209, "done": 2, "checks": 1},
            )
        )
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
    row = body["items"][0]
    assert row["thread"] is True
    assert row["thread_progress"] == {"posted": True, "upto": 209, "done": 2}
    assert row["recheck"] == 1
    assert row["media"] == "album"


async def test_deliveries_cursor_pagination(db):
    await _seed(db)
    async with db.write() as session:
        for msg_id in (43, 44):
            session.add(
                Delivery(
                    route_id=1,
                    source_id=1,
                    src_channel_id=555,
                    src_msg_id=msg_id,
                    dst_channel_id=777,
                    status=D_SENT,
                    strategy="forward",
                    origin="live",
                    attempts=1,
                )
            )
    first = await list_deliveries(
        status_filter=None,
        route_id=None,
        destination_id=None,
        origin=None,
        q=None,
        before_id=None,
        limit=2,
        db=db,
        _user=None,
    )
    assert first["has_more"] is True
    assert len(first["items"]) == 2
    second = await list_deliveries(
        status_filter=None,
        route_id=None,
        destination_id=None,
        origin=None,
        q=None,
        before_id=first["items"][-1]["id"],
        limit=2,
        db=db,
        _user=None,
    )
    assert second["has_more"] is False
    assert len(second["items"]) == 1


async def test_latency_reports_median_and_p95(db):
    """One slow retried album must not drag the headline latency up."""
    await _seed(db)
    async with db.write() as session:
        for msg_id, seconds in ((50, 1), (51, 2), (52, 3), (53, 100)):
            session.add(
                Delivery(
                    route_id=1,
                    source_id=1,
                    src_channel_id=555,
                    src_msg_id=msg_id,
                    dst_channel_id=777,
                    status=D_SENT,
                    strategy="forward",
                    origin="live",
                    attempts=1,
                    received_at=now() - timedelta(seconds=seconds),
                    sent_at=now(),
                )
            )

    body = await stats(account_id=1, db=db, _user=None)
    assert body["median_latency_seconds"] == 2.5
    assert body["p95_latency_seconds"] == 100
    assert body["avg_latency_seconds"] > 20
    # Rows without a started_at stamp still count end to end, but cannot be split.
    assert body["queue_median_seconds"] is None
    assert body["transfer_median_seconds"] is None


async def test_latency_separates_queue_wait_from_transfer(db):
    """A message can wait behind a big album and then upload in seconds."""
    await _seed(db)
    async with db.write() as session:
        session.add(
            Delivery(
                route_id=1,
                source_id=1,
                src_channel_id=555,
                src_msg_id=60,
                dst_channel_id=777,
                status=D_SENT,
                strategy="reupload",
                origin="live",
                attempts=1,
                received_at=now() - timedelta(seconds=600),
                started_at=now() - timedelta(seconds=5),
                sent_at=now(),
            )
        )

    body = await stats(account_id=1, db=db, _user=None)
    assert body["median_latency_seconds"] == 600
    assert body["transfer_median_seconds"] == 5
    assert body["queue_median_seconds"] == 595


async def test_latency_uses_the_first_claim_and_the_busy_time(db):
    """A retried row waited 100 s before its first attempt and spent 12 s sending."""
    await _seed(db)
    async with db.write() as session:
        session.add(
            Delivery(
                route_id=1,
                source_id=1,
                src_channel_id=555,
                src_msg_id=61,
                dst_channel_id=777,
                status=D_SENT,
                strategy="reupload",
                origin="live",
                attempts=1,
                received_at=now() - timedelta(seconds=900),
                first_claim_at=now() - timedelta(seconds=800),
                started_at=now() - timedelta(seconds=20),
                busy_ms=12_000,
                sent_at=now(),
            )
        )

    body = await stats(account_id=1, db=db, _user=None)
    assert body["queue_median_seconds"] == 100
    assert body["transfer_median_seconds"] == 12


async def test_a_delivery_payload_carries_its_timing(db):
    """The drawer needs the two stamps and the busy time, not just sent_at."""
    await _seed(db)
    async with db.write() as session:
        session.add(
            Delivery(
                route_id=1,
                source_id=1,
                src_channel_id=555,
                src_msg_id=62,
                dst_channel_id=777,
                status=D_SENT,
                strategy="forward",
                origin="live",
                attempts=1,
                received_at=now() - timedelta(seconds=300),
                first_claim_at=now() - timedelta(seconds=200),
                busy_ms=4_500,
                sent_at=now(),
            )
        )

    page = await list_deliveries(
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
    row = next(item for item in page["items"] if item["src_msg_id"] == 62)
    assert row["busy_ms"] == 4500
    assert row["first_claim_at"] is not None
    assert row["started_at"] is None


async def test_the_search_box_reads_the_post_text_too(db):
    """"which post was that?" is a text question; the channel title cannot answer it."""
    await _seed(db)
    async with db.write() as session:
        session.add(
            Delivery(
                route_id=1,
                source_id=1,
                src_channel_id=555,
                src_msg_id=43,
                dst_channel_id=777,
                status=D_SENT,
                strategy="forward",
                origin="live",
                attempts=1,
                preview="雪山 4K 航拍 合集",
            )
        )
    body = await list_deliveries(
        status_filter=None,
        route_id=None,
        destination_id=None,
        origin=None,
        q="航拍",
        before_id=None,
        limit=10,
        db=db,
        _user=None,
    )
    assert [row["src_msg_id"] for row in body["items"]] == [43]
    assert body["items"][0]["preview"] == "雪山 4K 航拍 合集"


async def test_a_row_without_a_preview_is_not_matched_by_text(db):
    await _seed(db)
    body = await list_deliveries(
        status_filter=None,
        route_id=None,
        destination_id=None,
        origin=None,
        q="航拍",
        before_id=None,
        limit=10,
        db=db,
        _user=None,
    )
    assert body["items"] == []

