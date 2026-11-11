"""RSS seeding: a feed that has never seen a post still has to show a past."""
from __future__ import annotations

from datetime import datetime, timedelta
from types import SimpleNamespace

from app.db.models import Account, RssFeed, RssItem, Source
from app.rss import seed as rss_seed
from app.rss import store as rss_store
from sqlalchemy import select
from telethon.tl import types


def _message(message_id: int, text: str = "", *, grouped_id=None) -> SimpleNamespace:
    return SimpleNamespace(
        id=message_id,
        message=text,
        entities=[],
        media=None,
        photo=None,
        document=None,
        file=None,
        grouped_id=grouped_id,
        date=datetime(2026, 10, 1, 12, 0),
        action=None,
    )


def _photo(message_id: int, grouped_id=None) -> SimpleNamespace:
    photo = types.Photo(
        id=message_id,
        access_hash=1,
        file_reference=b"",
        date=None,
        sizes=[types.PhotoSize(type="x", w=1280, h=720, size=200_000)],
        dc_id=2,
    )
    message = _message(message_id, "", grouped_id=grouped_id)
    message.photo = photo
    message.media = types.MessageMediaPhoto(photo=photo)
    message.file = SimpleNamespace(size=200_000)
    return message


class FakeClient:
    """Answers the one read seeding does: the tail of a channel."""

    def __init__(self, histories=None, *, broken=()):
        self.histories = histories or {}
        self.broken = set(broken)
        self.calls = []
        self.max_ids = []

    async def get_messages(self, peer, ids=None, limit=None, max_id=None, **_kwargs):
        channel_id = getattr(peer, "channel_id", None)
        self.calls.append((channel_id, limit))
        self.max_ids.append(max_id)
        if channel_id in self.broken:
            raise RuntimeError("flood wait")
        rows = list(self.histories.get(channel_id, []))
        if max_id:
            rows = [row for row in rows if row.id < int(max_id)]
        return rows[: limit or None]


async def _channels(db, *channels) -> list[int]:
    async with db.write() as session:
        session.add(Account(id=1, phone="+100", tg_user_id=1, session_enc="x", status="online"))
    ids: list[int] = []
    async with db.write() as session:
        for index, (channel_id, title, username) in enumerate(channels, start=1):
            session.add(
                Source(
                    id=index,
                    account_id=1,
                    channel_id=channel_id,
                    access_hash=9,
                    title=title,
                    username=username,
                )
            )
            ids.append(index)
    return ids


async def _feed(db, source_ids: list[int], **over) -> RssFeed:
    async with db.write() as session:
        return await rss_store.create_feed(session, url=db.url, account_id=1, source_ids=source_ids, **over)


async def _items(db, feed_id: int) -> list[RssItem]:
    async with db.read() as session:
        return list(
            (await session.scalars(select(RssItem).where(RssItem.feed_id == feed_id).order_by(RssItem.src_msg_id))).all()
        )


async def _seeded_at(db, feed_id: int):
    async with db.read() as session:
        row = await session.get(RssFeed, feed_id)
        return row.seeded_at


async def test_seeding_reads_the_recent_history_of_every_channel(db, settings):
    ids = await _channels(db, (555, "源频道", "news"), (556, "第二频道", None))
    feed = await _feed(db, ids)
    client = FakeClient(
        {
            555: [_message(9, "第三条"), _message(8, "第二条"), _message(7, "第一条")],
            556: [_message(20, "另一条")],
        }
    )
    runtime = SimpleNamespace(client=client, sources={})

    result = await rss_seed.seed_feed(db, runtime, feed, settings)

    assert result == {"channels": 2, "items": 4}
    rows = await _items(db, feed.id)
    # The identity is the channel message itself, exactly what a live item would get.
    assert [(row.src_channel_id, row.src_msg_id) for row in rows] == [(555, 7), (555, 8), (555, 9), (556, 20)]
    assert rows[0].link == "https://t.me/news/7"
    assert rows[0].channel_title == "源频道"
    # A channel without a username can only be linked by id.
    assert rows[3].link == "https://t.me/c/556/20"
    assert await _seeded_at(db, feed.id) is not None


async def test_seeding_twice_adds_nothing(db, settings):
    ids = await _channels(db, (555, "源频道", "news"))
    feed = await _feed(db, ids)
    client = FakeClient({555: [_message(7, "第一条")]})
    runtime = SimpleNamespace(client=client, sources={})

    await rss_seed.seed_feed(db, runtime, feed, settings)
    again = await rss_seed.seed_feed(db, runtime, feed, settings)

    assert again["items"] == 0
    assert len(await _items(db, feed.id)) == 1


async def test_seeding_stops_at_the_feed_window(db, settings):
    ids = await _channels(db, (555, "源频道", "news"))
    feed = await _feed(db, ids, max_items=2)
    client = FakeClient({555: [_message(message_id) for message_id in range(9, 4, -1)]})
    runtime = SimpleNamespace(client=client, sources={})

    result = await rss_seed.seed_feed(db, runtime, feed, settings)

    assert result["items"] == 2
    assert len(await _items(db, feed.id)) == 2


async def test_a_full_window_is_marked_seeded_without_reading_anything(db, settings):
    ids = await _channels(db, (555, "源频道", "news"))
    feed = await _feed(db, ids, max_items=1)
    async with db.write() as session:
        await rss_store.add_item(
            session,
            feed,
            url=db.url,
            channel_id=555,
            msg_id=1,
            text="已经有一条了",
            link="https://t.me/news/1",
            published=datetime(2026, 10, 1, 12, 0),
        )
    client = FakeClient({555: [_message(7)]})
    runtime = SimpleNamespace(client=client, sources={})

    result = await rss_seed.seed_feed(db, runtime, feed, settings)

    assert result["items"] == 0
    # History reads cost the account's flood budget, so a full window must not ask.
    assert client.calls == []
    assert await _seeded_at(db, feed.id) is not None


async def test_one_unreadable_channel_does_not_cost_the_whole_seed(db, settings):
    ids = await _channels(db, (555, "源频道", "news"), (556, "第二频道", "second"))
    feed = await _feed(db, ids)
    client = FakeClient({556: [_message(20, "另一条")]}, broken={555})
    runtime = SimpleNamespace(client=client, sources={})

    result = await rss_seed.seed_feed(db, runtime, feed, settings)

    assert result == {"channels": 1, "items": 1}
    assert [row.src_msg_id for row in await _items(db, feed.id)] == [20]


async def test_seeding_keeps_an_album_together(db, settings):
    ids = await _channels(db, (555, "源频道", "news"))
    feed = await _feed(db, ids)
    client = FakeClient({555: [_photo(12, 77), _photo(13, 77), _photo(14, 88)]})
    runtime = SimpleNamespace(client=client, sources={})

    result = await rss_seed.seed_feed(db, runtime, feed, settings)

    # Two albums, not three posts: the gallery is one unit of content.
    assert result["items"] == 2
    rows = await _items(db, feed.id)
    assert [entry["msg"] for entry in rows[0].media_json] == [12, 13]


async def test_leftovers_from_another_channel_do_not_fill_the_window(db, settings):
    ids = await _channels(db, (555, "源频道", "news"))
    feed = await _feed(db, ids, max_items=2)
    # A post of a channel this feed never followed, left behind by an older subscription.
    async with db.write() as session:
        for msg_id in (1, 2):
            await rss_store.add_item(
                session,
                feed,
                url=db.url,
                channel_id=999,
                msg_id=msg_id,
                text="别人的帖子",
                link=f"https://t.me/c/999/{msg_id}",
                published=datetime(2025, 1, 1, 12, 0),
            )
    client = FakeClient({555: [_message(8, "第二条"), _message(7, "第一条")]})
    runtime = SimpleNamespace(client=client, sources={})

    result = await rss_seed.seed_feed(db, runtime, feed, settings)

    # The window is measured against the feed's own channels, so the leftovers cannot
    # pass for a full window and the seed actually asks Telegram for history.
    assert result["items"] == 2
    assert [call[0] for call in client.calls] == [555]
    assert sorted(row.src_msg_id for row in await _items(db, feed.id)) == [1, 2, 7, 8]


async def test_seeding_skips_a_disconnected_account(db, settings):
    ids = await _channels(db, (555, "源频道", "news"))
    feed = await _feed(db, ids)

    result = await rss_seed.seed_feed(db, SimpleNamespace(client=None, sources={}), feed, settings)

    assert result == {"channels": 0, "items": 0}
    assert await _seeded_at(db, feed.id) is None


async def test_seeding_continues_below_what_the_feed_already_holds(db, settings):
    """Reading the newest messages again would only re-find stored posts."""
    ids = await _channels(db, (555, "源频道", "news"))
    feed = await _feed(db, ids, max_items=4)
    async with db.write() as session:
        session.add(
            RssItem(
                feed_id=feed.id,
                src_channel_id=555,
                src_msg_id=10,
                channel_title="源频道",
                title="t",
                text="t",
                html="<p>t</p>",
                media_json=[],
                link="https://t.me/news/10",
                published_at=datetime(2026, 10, 1, 12, 0),
            )
        )
    history = []
    for message_id in range(12, 0, -1):
        message = _message(message_id)
        message.date = datetime(2026, 10, 1, 12, 0) + timedelta(minutes=message_id)
        history.append(message)
    client = FakeClient({555: history})

    result = await rss_seed.seed_feed(db, SimpleNamespace(client=client, sources={}), feed, settings, limit=4)

    assert client.max_ids == [10]
    assert result["items"] == 3
    assert sorted(row.src_msg_id for row in await _items(db, feed.id)) == [7, 8, 9, 10]


async def test_the_history_read_is_wider_than_the_window(db, settings):
    """An album is up to ten messages carrying one caption.

    Reading exactly as many messages as posts wanted can therefore come back with a
    tenth of the window, which is how a single-channel feed ends up half empty.
    """
    ids = await _channels(db, (555, "源频道", "news"))
    feed = await _feed(db, ids, max_items=6)
    client = FakeClient({555: [_message(message_id) for message_id in range(60, 0, -1)]})
    runtime = SimpleNamespace(client=client, sources={})

    result = await rss_seed.seed_feed(db, runtime, feed, settings, limit=6)

    assert result["items"] == 6
    channel_id, limit = client.calls[0]
    assert channel_id == 555
    assert limit >= 20

async def test_a_flooded_channel_parks_the_whole_account(db, settings):
    from telethon import errors

    ids = await _channels(db, (555, '源频道', 'news'))
    feed = await _feed(db, ids)

    seen: list[float] = []

    class Flooded:
        async def get_messages(self, peer, ids=None, limit=None, max_id=None, **_kwargs):
            # Longer than FLOOD_WAIT_LIMIT, so the retry loop gives up instead of sleeping
            # for a minute in the middle of the test suite.
            raise errors.FloodWaitError(request=None, capture=60)

    runtime = SimpleNamespace(
        client=Flooded(),
        sources={555: SimpleNamespace(access_hash=9)},
        note_history_flood=seen.append,
    )
    result = await rss_seed.seed_feed(db, runtime, feed, settings)
    assert seen == [60.0], 'the account window must learn about the wait'
    assert result['items'] == 0

async def test_every_channel_read_takes_the_pacing_slot_first(db, settings):
    """A feed of many channels is many GetHistory calls, not one."""
    ids = await _channels(db, (555, "源频道", "news"), (556, "第二频道", None))
    feed = await _feed(db, ids)
    order: list[str] = []

    class Paced(FakeClient):
        async def get_messages(self, peer, ids=None, **kwargs):
            order.append("get")
            return await super().get_messages(peer, ids=ids, **kwargs)

    client = Paced({555: [_message(7, "第一条")], 556: [_message(20, "另一条")]})
    runtime = SimpleNamespace(client=client, sources={})

    async def pace() -> None:
        order.append("pace")

    runtime.pace_history = pace
    await rss_seed.seed_feed(db, runtime, feed, settings)

    assert order == ["pace", "get", "pace", "get"]
