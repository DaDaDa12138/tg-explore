from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from app.db.models import (
    D_PENDING,
    D_SKIPPED,
    Account,
    Delivery,
    Destination,
    Folder,
    FolderSource,
    Route,
    Source,
)
from app.pipeline.ingest import Ingestor
from app.utils import now
from sqlalchemy import select
from telethon.tl import types


def _photo_message(
    message_id: int, photo_id: int, *, grouped_id=None, text="caption", date=None
) -> SimpleNamespace:
    photo = types.Photo(id=photo_id, access_hash=1, file_reference=b"", date=None, sizes=[], dc_id=2)
    return SimpleNamespace(
        id=message_id,
        message=text,
        media=types.MessageMediaPhoto(photo=photo),
        photo=photo,
        document=None,
        action=None,
        grouped_id=grouped_id,
        date=date,
    )


def _video_message(
    message_id: int,
    *,
    width: int = 640,
    height: int = 360,
    size: int = 5_000_000,
    text: str = "clip",
    grouped_id=None,
    replies: int = 0,
) -> SimpleNamespace:
    document = types.Document(
        id=message_id + 900,
        access_hash=1,
        file_reference=b"",
        date=None,
        mime_type="video/mp4",
        size=size,
        dc_id=2,
        attributes=[types.DocumentAttributeVideo(duration=12, w=width, h=height)],
    )
    return SimpleNamespace(
        id=message_id,
        message=text,
        media=types.MessageMediaDocument(document=document),
        photo=None,
        document=document,
        action=None,
        grouped_id=grouped_id,
        date=None,
        replies=SimpleNamespace(replies=replies) if replies else None,
    )


async def _set_route(db, **fields) -> None:
    async with db.write() as session:
        route = await session.scalar(select(Route))
        for key, value in fields.items():
            setattr(route, key, value)


async def _seed(db) -> dict[str, int]:
    async with db.write() as session:
        account = Account(phone="+10000000001", status="online")
        session.add(account)
        await session.flush()
        folder = Folder(account_id=account.id, folder_id=1, kind="filter", title="News")
        destination = Destination(account_id=account.id, channel_id=555, title="Target", can_post=True)
        source = Source(account_id=account.id, channel_id=111, title="Source A")
        session.add_all([folder, destination, source])
        await session.flush()
        session.add(FolderSource(folder_id=folder.id, source_id=source.id))
        session.add(
            Route(
                account_id=account.id,
                folder_id=folder.id,
                destination_id=destination.id,
                mode="forward",
                enabled=True,
            )
        )
        await session.flush()
        return {
            "account": account.id,
            "source": source.id,
            "destination_channel": destination.channel_id,
            "route": 1,
        }


async def test_enqueue_creates_delivery_and_advances_cursor(db, settings):
    ids = await _seed(db)
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
    ingestor = Ingestor(db, ids["account"], settings)

    result = await ingestor.enqueue(source, [_photo_message(10, 777)])
    assert result == {"created": 1, "skipped": 0, "routes": 1}

    from app.db.models import Delivery

    async with db.read() as session:
        delivery = await session.scalar(__import__("sqlalchemy").select(Delivery))
        assert delivery.dst_channel_id == 555
        assert delivery.status == "pending"
        refreshed = await session.get(Source, ids["source"])
        assert refreshed.last_msg_id == 10


async def test_same_channel_repeat_is_delivered(db, settings):
    """Posting the same file twice is two messages, not a duplicate."""
    ids = await _seed(db)
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
    ingestor = Ingestor(db, ids["account"], settings)

    await ingestor.enqueue(source, [_photo_message(10, 777)])
    second = await ingestor.enqueue(source, [_photo_message(11, 777)])
    assert second == {"created": 1, "skipped": 0, "routes": 1}


async def test_the_same_file_from_another_channel_is_skipped(db, settings):
    """Cross-channel de-duplication is what the claim is really for."""
    ids = await _seed(db)
    async with db.write() as session:
        other = Source(account_id=ids["account"], channel_id=222, title="Source B")
        session.add(other)
        await session.flush()
        folder_id = await session.scalar(
            __import__("sqlalchemy").select(FolderSource.folder_id).where(
                FolderSource.source_id == ids["source"]
            )
        )
        session.add(FolderSource(folder_id=folder_id, source_id=other.id))
        await session.flush()
        other_id = other.id

    async with db.read() as session:
        source = await session.get(Source, ids["source"])
        second_source = await session.get(Source, other_id)
    ingestor = Ingestor(db, ids["account"], settings)

    first = await ingestor.enqueue(source, [_photo_message(10, 777)])
    second = await ingestor.enqueue(second_source, [_photo_message(5, 777)])
    assert first["created"] == 1
    assert second == {"created": 0, "skipped": 1, "routes": 1}


async def test_service_messages_are_ignored(db, settings):
    ids = await _seed(db)
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
    ingestor = Ingestor(db, ids["account"], settings)
    message = _photo_message(12, 888)
    message.action = object()

    result = await ingestor.enqueue(source, [message])
    assert result["created"] == 0


async def test_comment_route_queues_one_delivery_per_post(db, settings):
    """A teaser album is one unit when the real content lives in the comments."""
    ids = await _seed(db)
    async with db.write() as session:
        route = await session.get(Route, ids["route"])
        route.include_comments = True
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
    ingestor = Ingestor(db, ids["account"], settings)

    album = [
        _photo_message(10, 7000, grouped_id=55, text="teaser"),
        _photo_message(11, 7001, grouped_id=55, text=""),
        _photo_message(12, 7002, grouped_id=55, text=""),
    ]
    result = await ingestor.enqueue(source, album)

    assert result == {"created": 1, "skipped": 0, "routes": 1}
    async with db.read() as session:
        rows = (await session.scalars(select(Delivery))).all()
    assert len(rows) == 1, "one delivery covers the post and its thread"
    assert rows[0].src_msg_id == 10
    assert rows[0].thread_json == {"root": 10, "album": [10, 11, 12], "done": 0}


async def test_a_comment_route_waits_for_the_discussion_to_fill_up(db, settings):
    """Comments arrive minutes after the post; sending at once loses the gallery."""
    ids = await _seed(db)
    async with db.write() as session:
        route = await session.get(Route, ids["route"])
        route.include_comments = True
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
    ingestor = Ingestor(db, ids["account"], settings)

    posted = datetime.now(timezone.utc) - timedelta(minutes=3)
    message = _photo_message(10, 7000, date=posted)
    message.replies = SimpleNamespace(replies=4)
    await ingestor.enqueue(source, [message])

    async with db.read() as session:
        row = (await session.scalars(select(Delivery))).one()
    expected = posted.replace(tzinfo=None) + timedelta(seconds=settings.thread_delay_seconds)
    assert abs((row.next_attempt_at - expected).total_seconds()) < 2
    assert row.next_attempt_at > now(), "a three minute old post is not read yet"


async def test_an_old_post_is_due_at_once_even_on_a_comment_route(db, settings):
    """Catching up on yesterday's history must not add another twenty minutes."""
    ids = await _seed(db)
    async with db.write() as session:
        route = await session.get(Route, ids["route"])
        route.include_comments = True
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
    ingestor = Ingestor(db, ids["account"], settings)

    posted = datetime.now(timezone.utc) - timedelta(hours=2)
    await ingestor.enqueue(source, [_photo_message(10, 7000, date=posted)])

    async with db.read() as session:
        row = (await session.scalars(select(Delivery))).one()
    assert row.next_attempt_at <= now() + timedelta(seconds=2)


async def test_a_route_without_comments_does_not_wait(db, settings):
    ids = await _seed(db)
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
    ingestor = Ingestor(db, ids["account"], settings)

    posted = datetime.now(timezone.utc) - timedelta(minutes=3)
    await ingestor.enqueue(source, [_photo_message(10, 7000, date=posted)])

    async with db.read() as session:
        row = (await session.scalars(select(Delivery))).one()
    assert row.thread_json is None
    assert row.next_attempt_at <= now() + timedelta(seconds=2)


async def test_backfill_does_not_move_cursor(db, settings):
    ids = await _seed(db)
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
        source.last_msg_id = 5
        await session.commit()
    ingestor = Ingestor(db, ids["account"], settings)

    await ingestor.enqueue(source, [_photo_message(99, 4242)], origin="backfill")
    async with db.read() as session:
        refreshed = await session.get(Source, ids["source"])
        assert refreshed.last_msg_id == 5


async def test_an_advert_is_recorded_as_skipped_instead_of_delivered(db, settings):
    """Dropping a post silently makes "why is it missing?" unanswerable."""
    ids = await _seed(db)
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
    ingestor = Ingestor(db, ids["account"], settings)

    ad = _photo_message(11, 888, text="1820848.com 人民币平台 顶尖博彩平台 返水无上限 8k3194.com")
    result = await ingestor.enqueue(source, [ad])

    assert result == {"created": 0, "skipped": 1, "routes": 1}
    async with db.read() as session:
        row = await session.scalar(select(Delivery))
        assert row.status == "skipped"
        assert row.error.startswith("AD:")
        assert row.src_msg_id == 11
        # The cursor still advances: an advert is a message that was seen.
        refreshed = await session.get(Source, ids["source"])
        assert refreshed.last_msg_id == 11


async def test_a_route_can_keep_its_adverts(db, settings):
    ids = await _seed(db)
    async with db.write() as session:
        route = await session.scalar(select(Route))
        route.filter_json = {"block_ads": False}
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
    ingestor = Ingestor(db, ids["account"], settings)

    ad = _photo_message(12, 889, text="1820848.com 人民币平台 顶尖博彩平台 返水无上限 8k3194.com")
    assert await ingestor.enqueue(source, [ad]) == {"created": 1, "skipped": 0, "routes": 1}


async def test_the_deployment_can_turn_the_advert_filter_off(db, settings):
    ids = await _seed(db)
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
    ingestor = Ingestor(db, ids["account"], settings.model_copy(update={"ad_filter": False}))

    ad = _photo_message(13, 890, text="1820848.com 人民币平台 顶尖博彩平台 返水无上限 8k3194.com")
    assert await ingestor.enqueue(source, [ad]) == {"created": 1, "skipped": 0, "routes": 1}


async def test_a_video_below_the_floor_is_not_queued_but_the_cursor_moves(db, settings):
    ids = await _seed(db)
    await _set_route(db, filter_json={"min_video_short_side": 720})
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
    ingestor = Ingestor(db, ids["account"], settings)

    teaser = _video_message(20, width=480, height=270, text="三秒预告")
    assert await ingestor.enqueue(source, [teaser]) == {"created": 0, "skipped": 1, "routes": 1}
    async with db.read() as session:
        row = await session.scalar(select(Delivery))
        # A refusal leaves a row of its own: the log line rotates away in days, and
        # "why is this post missing" has to stay answerable in the delivery list.
        assert (row.src_msg_id, row.status) == (20, D_SKIPPED)
        assert row.error == "FILTERED: 视频短边 270px 低于 720px"
        # Seen and judged, so the cursor still moves past it.
        refreshed = await session.get(Source, ids["source"])
        assert refreshed.last_msg_id == 20


async def test_a_post_whose_videos_are_all_below_the_floor_is_dropped_whole(db, settings):
    """The caption sits on the cover photo, so the photo may not go out alone."""
    ids = await _seed(db)
    await _set_route(db, filter_json={"min_video_short_side": 720})
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
    ingestor = Ingestor(db, ids["account"], settings)

    post = [
        _video_message(21, width=480, height=270, grouped_id=9),
        _photo_message(22, 888, grouped_id=9),
    ]
    assert await ingestor.enqueue(source, post) == {"created": 0, "skipped": 1, "routes": 1}
    async with db.read() as session:
        # One row for the post, on its cover: the decision was about the post.
        rows = (await session.scalars(select(Delivery))).all()
        assert [(row.src_msg_id, row.status) for row in rows] == [(21, D_SKIPPED)]
        assert "视频短边 270px" in rows[0].error
        refreshed = await session.get(Source, ids["source"])
        assert refreshed.last_msg_id == 22


async def test_one_video_above_the_floor_keeps_the_album_and_its_caption(db, settings):
    """A 480p teaser next to a 1080p file must not drag the whole post down."""
    ids = await _seed(db)
    await _set_route(db, filter_json={"min_video_short_side": 720})
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
    ingestor = Ingestor(db, ids["account"], settings)

    post = [
        _video_message(31, width=1920, height=1080, grouped_id=9),
        _video_message(32, width=480, height=270, grouped_id=9),
        _photo_message(33, 889, grouped_id=9),
    ]
    assert await ingestor.enqueue(source, post) == {"created": 2, "skipped": 1, "routes": 1}
    async with db.read() as session:
        rows = (await session.scalars(select(Delivery).order_by(Delivery.src_msg_id))).all()
        assert [(row.src_msg_id, row.status) for row in rows] == [
            (31, D_PENDING),
            (32, D_SKIPPED),
            (33, D_PENDING),
        ]


async def test_a_comment_route_skips_a_post_that_only_holds_a_teaser(db, settings):
    ids = await _seed(db)
    await _set_route(
        db,
        include_comments=True,
        filter_json={"min_video_short_side": 720, "min_video_bytes": 10 * 1024 * 1024},
    )
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
    ingestor = Ingestor(db, ids["account"], settings)

    teaser = _video_message(23, width=480, height=270, size=2_000_000, text="预告")
    assert await ingestor.enqueue(source, [teaser]) == {"created": 0, "skipped": 1, "routes": 1}
    async with db.read() as session:
        row = await session.scalar(select(Delivery))
        assert (row.status, row.error) == (D_SKIPPED, "FILTERED: 视频短边 270px 低于 720px")


async def test_a_forward_route_keeps_the_film_it_would_not_have_paid_for(db, settings):
    """`max_video_bytes` guards a mirroring bill, and a forward pays none of it."""
    ids = await _seed(db)
    await _set_route(db, filter_json={"max_video_bytes": 2 * 1024**3})
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
    ingestor = Ingestor(db, ids["account"], settings)

    film = _video_message(41, width=1920, height=1080, size=3 * 1024**3)
    assert await ingestor.enqueue(source, [film]) == {"created": 1, "skipped": 0, "routes": 1}
    async with db.read() as session:
        assert (await session.scalar(select(Delivery))).status == D_PENDING


async def test_a_source_that_refuses_forwarding_is_charged_for_the_cap(db, settings):
    ids = await _seed(db)
    await _set_route(db, filter_json={"max_video_bytes": 2 * 1024**3})
    async with db.write() as session:
        (await session.get(Source, ids["source"])).noforwards = True
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
    ingestor = Ingestor(db, ids["account"], settings)

    film = _video_message(42, width=1920, height=1080, size=3 * 1024**3)
    assert await ingestor.enqueue(source, [film]) == {"created": 0, "skipped": 1, "routes": 1}
    async with db.read() as session:
        row = await session.scalar(select(Delivery))
        assert (row.status, row.error) == (D_SKIPPED, "FILTERED: 视频 3072.0 MB 超过 2048.0 MB")


async def test_a_comment_route_still_queues_the_thread_of_a_dropped_post(db, settings):
    """The gallery a comment route exists for lives below the post, not in it."""
    ids = await _seed(db)
    await _set_route(db, include_comments=True, filter_json={"min_video_short_side": 720})
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
    ingestor = Ingestor(db, ids["account"], settings)

    teaser = _video_message(24, width=480, height=270, text="预告", replies=12)
    assert await ingestor.enqueue(source, [teaser]) == {"created": 1, "skipped": 0, "routes": 1}
    async with db.read() as session:
        row = await session.scalar(select(Delivery))
        assert row.thread_json["album"] == []
        assert row.thread_json["root"] == 24



async def test_a_delivery_keeps_the_start_of_the_post_for_searching(db, settings):
    """The list can be searched by what the post said, not only by channel name."""
    ids = await _seed(db)
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
    ingestor = Ingestor(db, ids["account"], settings)

    text = "  雪山航拍  \n\n" + "x" * 400
    await ingestor.enqueue(source, [_photo_message(10, 777, text=text)])
    async with db.read() as session:
        row = await session.scalar(select(Delivery))
    assert row.preview.startswith("雪山航拍 x")
    assert len(row.preview) == 200
    assert row.preview.endswith("…")


async def test_a_post_without_text_has_no_preview(db, settings):
    ids = await _seed(db)
    async with db.read() as session:
        source = await session.get(Source, ids["source"])
    ingestor = Ingestor(db, ids["account"], settings)

    await ingestor.enqueue(source, [_photo_message(11, 778, text="")])
    async with db.read() as session:
        row = await session.scalar(select(Delivery))
    assert row.preview is None



async def test_a_refused_claim_does_not_reserve_the_earlier_fingerprints(db, settings):
    """A photo id and a file hash are claimed together or not at all."""
    from app.db.models import Dedupe

    ids = await _seed(db)
    async with db.write() as session:
        session.add(
            Dedupe(
                account_id=ids["account"],
                fingerprint=f"{ids['destination_channel']}:doc:999",
                src_channel_id=999,
                src_msg_id=1,
            )
        )
    ingestor = Ingestor(db, ids["account"], settings)
    async with db.write() as session:
        claimed = await ingestor._claim(
            session, ids["destination_channel"], ["photo:1", "doc:999"], 111, 5
        )
    assert claimed is False
    async with db.read() as session:
        rows = list(await session.scalars(select(Dedupe)))
    assert [row.fingerprint for row in rows] == [f"{ids['destination_channel']}:doc:999"]
