"""RSS: rendering, storage and the public feed endpoints."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from app.db.models import RssFeed, RssItem, Source
from app.rss import media as rss_media
from app.rss import render
from app.rss import store as rss_store
from app.security.auth import CSRF_COOKIE
from sqlalchemy import select, update
from telethon.tl import types


def _text_message(text: str, entities=None) -> SimpleNamespace:
    return SimpleNamespace(
        id=1,
        message=text,
        entities=entities or [],
        media=None,
        photo=None,
        document=None,
        file=None,
        grouped_id=None,
        date=None,
        action=None,
    )


def _photo_message(message_id: int = 1, *, caption: str = "", grouped_id=None) -> SimpleNamespace:
    photo = types.Photo(
        id=message_id,
        access_hash=1,
        file_reference=b"",
        date=None,
        sizes=[types.PhotoSize(type="x", w=1280, h=720, size=200_000)],
        dc_id=2,
    )
    return SimpleNamespace(
        id=message_id,
        message=caption,
        entities=[],
        media=types.MessageMediaPhoto(photo=photo),
        photo=photo,
        document=None,
        file=SimpleNamespace(size=200_000),
        grouped_id=grouped_id,
        date=None,
        action=None,
    )


def _video_message(message_id: int = 2, *, size: int = 5_000_000) -> SimpleNamespace:
    document = types.Document(
        id=message_id + 900,
        access_hash=1,
        file_reference=b"",
        date=None,
        mime_type="video/mp4",
        size=size,
        dc_id=2,
        attributes=[
            types.DocumentAttributeVideo(duration=12, w=1280, h=720),
            types.DocumentAttributeFilename(file_name="clip.mp4"),
        ],
        thumbs=[types.PhotoSize(type="x", w=320, h=180, size=1024)],
    )
    return SimpleNamespace(
        id=message_id,
        message="clip",
        entities=[],
        media=types.MessageMediaDocument(document=document),
        photo=None,
        document=document,
        file=SimpleNamespace(size=size),
        grouped_id=None,
        date=None,
        action=None,
    )


def test_pub_date_is_rfc822_gmt():
    stamp = datetime(2002, 5, 19, 15, 21, 36)
    assert render.rfc822(stamp) == "Sun, 19 May 2002 15:21:36 GMT"


def test_html_escapes_markup_and_keeps_newlines():
    body = render.html_text(_text_message("<b>hi</b> & bye\nsecond line"))
    assert "&lt;b&gt;hi&lt;/b&gt; &amp; bye" in body
    assert "<br/>" in body
    assert body.startswith("<p>") and body.endswith("</p>")


def test_html_applies_entities_after_an_emoji():
    text = "😀加粗"
    entities = [types.MessageEntityBold(offset=2, length=2)]
    assert render.html_text(_text_message(text, entities)) == "<p>😀<strong>加粗</strong></p>"


def test_html_renders_a_text_link_with_rel_nofollow():
    text = "点这里"
    entities = [types.MessageEntityTextUrl(offset=0, length=3, url="https://example.com/a?b=1&c=2")]
    body = render.html_text(_text_message(text, entities))
    assert 'href="https://example.com/a?b=1&amp;c=2"' in body
    assert 'rel="nofollow"' in body


def test_media_entries_describe_a_photo_and_a_video():
    photo = render.media_entries(_photo_message())[0]
    assert photo["kind"] == "photo" and photo["size"] == 200_000 and photo["w"] == 1280
    video = render.media_entries(_video_message())[0]
    assert video["kind"] == "video"
    assert video["mime"] == "video/mp4"
    assert video["name"] == "clip.mp4"
    assert video["thumb"] is True
    assert video["duration"] == 12


def test_item_title_uses_the_first_line_then_the_kind():
    stamp = datetime(2026, 10, 28, 20, 31)
    assert render.item_title("标题\n正文", [], stamp) == "标题"
    assert render.item_title("   ", [{"kind": "photo"}], stamp) == "[图片] 10-28 20:31"


def test_summary_collapses_whitespace_and_truncates():
    assert render.summary("a\n\n  b") == "a b"
    long = "x" * 400
    assert len(render.summary(long)) == 280
    assert render.summary(long).endswith("…")

def _feed(**over):
    base = dict(
        id=1,
        token="a" * 32,
        title="源 → 目标",
        description="",
        language="zh-CN",
        media_max_bytes=10 * 1024 * 1024,
        include_media=True,
        max_items=50,
        updated_at=datetime(2026, 10, 28, 20, 0),
    )
    base.update(over)
    return SimpleNamespace(**base)


def _item(**over):
    base = dict(
        id=7,
        src_channel_id=555,
        src_msg_id=42,
        title="标题",
        text="正文",
        html="<p>正文</p>",
        link="https://t.me/c/555/42",
        channel_title="源频道",
        published_at=datetime(2026, 10, 28, 20, 31),
        media_json=[],
    )
    base.update(over)
    return SimpleNamespace(**base)


def test_guid_is_the_message_identity_not_the_link():
    # A rotated token must not make every entry look new to a reader, and a t.me/c
    # link is not a permalink for anyone outside the channel.
    xml = render.build_feed(_feed(), [_item()], base="https://example.com").decode()
    assert 'isPermaLink="false">tgcopy:555:42</guid>' in xml
    assert "https://t.me/c/555/42</guid>" not in xml


def test_media_rss_medium_follows_the_attachment_kind():
    media = [{"kind": "audio", "mime": "audio/mpeg", "size": 1000, "w": 0, "h": 0, "name": None, "duration": 3, "thumb": False}]
    xml = render.build_feed(_feed(), [_item(media_json=media)], base="https://example.com").decode()
    assert 'medium="audio"' in xml

def test_a_post_without_text_still_describes_its_attachments():
    # Some readers show only <description> and never render content:encoded; a
    # caption-less album used to arrive as a blank line.
    media = [
        {"kind": "photo", "mime": "image/jpeg", "size": 1000, "w": 10, "h": 10, "name": None, "duration": 0, "thumb": False},
        {"kind": "photo", "mime": "image/jpeg", "size": 1000, "w": 10, "h": 10, "name": None, "duration": 0, "thumb": False},
        {"kind": "video", "mime": "video/mp4", "size": 2000, "w": 10, "h": 10, "name": None, "duration": 3, "thumb": True},
    ]
    xml = render.build_feed(_feed(), [_item(text="", html="", media_json=media)], base="https://example.com").decode()
    assert "<description>2 张图片、1 个视频</description>" in xml


def test_text_wins_over_the_attachment_count():
    media = [{"kind": "video", "mime": "video/mp4", "size": 2000, "w": 10, "h": 10, "name": None, "duration": 3, "thumb": True}]
    xml = render.build_feed(_feed(), [_item(media_json=media)], base="https://example.com").decode()
    assert "<description>正文</description>" in xml


# --- storage -------------------------------------------------------------


async def _seed_route(db, *, username: str | None = None):
    from app.db.models import Account, Destination, Route, Source

    async with db.write() as session:
        session.add(Account(phone="+10000000001"))
    async with db.write() as session:
        session.add(Source(account_id=1, channel_id=555, title="源频道", username=username))
        session.add(Destination(account_id=1, channel_id=777, title="目标频道"))
    async with db.write() as session:
        session.add(Route(account_id=1, source_id=1, destination_id=1, mode="forward"))
    async with db.read() as session:
        return await session.scalar(select(Route).where(Route.id == 1))


async def test_create_feed_links_the_channels_and_keeps_its_token(db):
    await _seed_route(db)
    async with db.write() as session:
        feed = await rss_store.create_feed(session, url=db.url, account_id=1, source_ids=[1], title="我的订阅")
        token = feed.token
        feed_id = feed.id
        assert len(token) == 32 and int(token, 16) >= 0
        assert await rss_store.channel_counts(session, [feed_id]) == {feed_id: 1}
        assert [row.channel_id for row in await rss_store.channels_of(session, feed_id)] == [555]
    async with db.read() as session:
        again = await session.get(RssFeed, feed_id)
    assert again.token == token
    assert again.title == "我的订阅"
    # A subscription owes nothing to a rule: it reads the channel itself.
    assert again.route_id is None


async def test_record_post_ignores_a_backfill(db):
    await _seed_route(db)
    root = _text_message("hello")
    async with db.write() as session:
        feed = await rss_store.create_feed(session, url=db.url, account_id=1, source_ids=[1])
        source = await session.get(Source, 1)
        made = await rss_store.record_post(session, source, [root], root, "backfill", feed, url=db.url)
        assert made == []
        made = await rss_store.record_post(session, source, [root], root, "live", feed, url=db.url)
        assert len(made) == 1
        # The same post seen twice (live then catch-up) must not duplicate the item.
        made = await rss_store.record_post(session, source, [root], root, "catchup", feed, url=db.url)
        assert made == []
        assert await rss_store.count_items(session, feed.id) == 1


async def test_the_window_never_deletes_what_retention_keeps(db):
    await _seed_route(db)
    async with db.write() as session:
        feed = await rss_store.create_feed(session, url=db.url, account_id=1, source_ids=[1])
        feed.max_items = 3
        source = await session.get(Source, 1)
        for msg_id in range(1, 8):
            message = _text_message(f"post {msg_id}")
            message.id = msg_id
            message.date = datetime(2026, 1, msg_id, tzinfo=timezone.utc)
            await rss_store.record_post(session, source, [message], message, "live", feed, url=db.url)
        rows = await rss_store.items(session, feed.id, limit=feed.max_items)
        # The window is a view, not a delete order: all seven posts still exist, so an
        # old entry keeps its picture for as long as retention allows.
        assert [row.src_msg_id for row in rows] == [7, 6, 5]
        assert await rss_store.count_items(session, feed.id) == 7
        assert [row.src_msg_id for row in await rss_store.items(session, feed.id, limit=2, order="asc")] == [1, 2]


async def test_prune_items_needs_both_the_message_date_and_the_arrival_date(db):
    await _seed_route(db)
    async with db.write() as session:
        feed = await rss_store.create_feed(session, url=db.url, account_id=1, source_ids=[1])
        source = await session.get(Source, 1)
        for msg_id in range(1, 8):
            message = _text_message(f"post {msg_id}")
            message.id = msg_id
            message.date = datetime(2026, 1, msg_id, tzinfo=timezone.utc)
            await rss_store.record_post(session, source, [message], message, "live", feed, url=db.url)
        # Every message is older than the window, but the rows just arrived: this is a
        # feed seeded from a channel that has been quiet for a year, and sweeping it
        # would leave the reader with an empty feed that stays empty.
        assert await rss_store.prune_items(session, 3, at=datetime(2026, 1, 9, 12, 0)) == 0
        assert await rss_store.count_items(session, feed.id) == 7
        # Age the arrivals too, and the ones whose message date is also past the window
        # go: three days before 2026-01-09 12:00 is 2026-01-06 12:00, so post 7 stays.
        await session.execute(
            update(RssItem).where(RssItem.src_msg_id < 7).values(created_at=datetime(2026, 1, 2))
        )
        removed = await rss_store.prune_items(session, 3, at=datetime(2026, 1, 9, 12, 0))
        rows = await rss_store.items(session, feed.id)
        assert removed == 6
        assert [row.src_msg_id for row in rows] == [7]
        assert await rss_store.prune_items(session, 0) == 0


def test_deep_link_prefers_a_username():
    source = SimpleNamespace(username="news", channel_id=555)
    assert rss_store.deep_link(source, 12) == "https://t.me/news/12"
    assert rss_store.deep_link(SimpleNamespace(username=None, channel_id=555), 12) == "https://t.me/c/555/12"


# --- range parsing -------------------------------------------------------


async def test_stream_never_yields_more_than_the_window():
    # Telegram returns whole 4 KB blocks, so a 100 byte range comes back as 4096;
    # yielding them all would exceed the declared Content-Length.
    class Sender:
        async def read_range(self, message, offset, length):
            return b"x" * 4096

    chunks = [chunk async for chunk in rss_media.stream(Sender(), SimpleNamespace(), 0, 99)]
    assert sum(len(chunk) for chunk in chunks) == 100


async def test_every_range_read_starts_on_a_chunk_boundary():
    # Telegram rejects the limit Telethon computes for an unaligned offset
    # (LimitInvalidError), so a range that starts mid-chunk must be read from the
    # chunk boundary and sliced here.
    from app.pipeline.deliver import DOWNLOAD_CHUNK

    class Sender:
        def __init__(self):
            self.calls = []

        async def read_range(self, message, offset, length):
            self.calls.append((offset, length))
            assert offset % DOWNLOAD_CHUNK == 0
            assert length == DOWNLOAD_CHUNK
            return b"y" * length

    sender = Sender()
    chunks = [chunk async for chunk in rss_media.stream(sender, SimpleNamespace(), 1000, 700000)]
    assert sum(len(chunk) for chunk in chunks) == 699001
    assert sender.calls[0] == (0, DOWNLOAD_CHUNK)
    assert all(offset % DOWNLOAD_CHUNK == 0 for offset, _ in sender.calls)


async def test_read_prefix_slices_out_the_bytes_before_the_range():
    from app.pipeline.deliver import DOWNLOAD_CHUNK

    class Sender:
        def __init__(self):
            self.calls = []

        async def read_range(self, message, offset, length):
            self.calls.append((offset, length))
            return bytes(range(256)) * (DOWNLOAD_CHUNK // 256)

    sender = Sender()
    data = await rss_media.read_prefix(sender, SimpleNamespace(), 1000, 16)
    assert sender.calls == [(0, DOWNLOAD_CHUNK)]
    assert data == (bytes(range(256)) * (DOWNLOAD_CHUNK // 256))[1000:1016]


def test_etag_ignores_the_fetch_counter_but_follows_the_items():
    feed = _feed()
    items = [_item(id=2), _item(id=1)]
    first = render.etag(feed, items)
    # Polling bumps updated_at on every fetch, which must not look like new content.
    feed.updated_at = feed.updated_at + timedelta(minutes=5)
    assert render.etag(feed, items) == first
    assert render.etag(feed, [_item(id=3), *items]) != first
    feed.title = "改了标题"
    assert render.etag(feed, items) != first


def test_parse_range_understands_the_three_forms():
    assert rss_media.parse_range(None, 1000) is None
    assert rss_media.parse_range("bytes=0-99", 1000) == (0, 99)
    assert rss_media.parse_range("bytes=900-", 1000) == (900, 999)
    assert rss_media.parse_range("bytes=-100", 1000) == (900, 999)
    # A range past the end is clamped, not rejected: players ask for more than exists.
    assert rss_media.parse_range("bytes=0-99999", 1000) == (0, 999)


def test_parse_range_rejects_impossible_windows():
    for header in ("bytes=1000-", "bytes=500-400", "bytes=abc-def", "bytes=-0"):
        with pytest.raises(rss_media.RangeNotSatisfiable):
            rss_media.parse_range(header, 1000)


# --- HTTP -----------------------------------------------------------------


def _csrf(client) -> dict:
    return {"x-csrf-token": client.cookies.get(CSRF_COOKIE)}


def _subscription(client, **over) -> dict:
    """The subscription over the seeded channel, created on first use in a test."""
    feeds = client.get("/api/rss/feeds?account_id=1").json()["feeds"]
    if feeds:
        return feeds[0]
    payload = {"account_id": 1, "source_ids": [1], **over}
    response = client.post("/api/rss/feeds", json=payload, headers=_csrf(client))
    assert response.status_code == 201, response.text
    return response.json()


async def test_a_feed_made_before_the_channel_model_keeps_its_channels(db):
    await _seed_route(db)
    async with db.write() as session:
        feed = RssFeed(route_id=1, account_id=1, token="b" * 32, enabled=True, title="旧订阅")
        session.add(feed)
        await session.flush()
        feed_id = feed.id
    # Every start runs the schema upgrade; a rule-bound feed gets that rule's channels.
    # Drop the version row so this start takes the pre-Alembic adoption path.
    async with db.engine.begin() as conn:
        await conn.exec_driver_sql("DELETE FROM alembic_version")
    await db.migrate()
    async with db.read() as session:
        assert [row.channel_id for row in await rss_store.channels_of(session, feed_id)] == [555]
    await db.migrate()
    async with db.read() as session:
        # A feed that already follows a channel is left alone, so a restart is free.
        assert [row.channel_id for row in await rss_store.channels_of(session, feed_id)] == [555]


def _seed_app(settings):
    """Write a route into the running app's database (the fixtures share one file)."""
    import asyncio

    from app.db.models import Account, Destination, Route, Source
    from app.db.session import Database

    async def run():
        database = Database(settings.db_url)
        await database.migrate()
        try:
            async with database.write() as session:
                session.add(Account(phone="+10000000002"))
            async with database.write() as session:
                session.add(Source(account_id=1, channel_id=555, title="源频道", username="news"))
                session.add(Destination(account_id=1, channel_id=777, title="目标频道"))
            async with database.write() as session:
                session.add(Route(account_id=1, source_id=1, destination_id=1, mode="forward"))
        finally:
            await database.close()

    asyncio.run(run())


def test_feed_endpoint_serves_xml_with_a_cacheable_etag(client, admin, settings):
    _seed_app(settings)
    first = client.post("/api/rss/feeds", json={"account_id": 1, "source_ids": [1]}, headers=_csrf(client))
    assert first.status_code == 201, first.text
    body = first.json()
    assert body["url"].endswith(f"/rss/{body['token']}.xml")
    # The UI needs the server ceiling, otherwise a bigger number silently does nothing.
    assert body["media_max_bytes_limit"] == settings.rss_media_max_bytes
    # Provisioning is idempotent: opening the tab twice must not rotate the address.
    assert _subscription(client)["token"] == body["token"]

    feed = client.get(f"/rss/{body['token']}.xml")
    assert feed.status_code == 200, feed.text
    assert feed.headers["content-type"].startswith("application/rss+xml")
    # The SPA's no-store middleware must not reach /rss/: readers rely on the ETag.
    assert "no-store" not in feed.headers["cache-control"]
    assert b"<rss" in feed.content
    tag = feed.headers["etag"]
    again = client.get(f"/rss/{body['token']}.xml", headers={"If-None-Match": tag})
    assert again.status_code == 304


def test_feed_endpoint_hides_unknown_and_disabled_feeds(client, admin, settings):
    _seed_app(settings)
    feed = _subscription(client)
    token = feed["token"]
    assert client.get("/rss/nope.xml").status_code == 404
    assert client.patch(f"/api/rss/feeds/{feed['id']}", json={"enabled": False}, headers=_csrf(client)).status_code == 200
    assert client.get(f"/rss/{token}.xml").status_code == 404


def test_rotating_the_token_revokes_the_old_address(client, admin, settings):
    _seed_app(settings)
    old = _subscription(client)["token"]
    rotated = client.post(f"/api/rss/feeds/{_subscription(client)['id']}/rotate", headers=_csrf(client))
    assert rotated.status_code == 200
    new = rotated.json()["token"]
    assert new != old
    assert client.get(f"/rss/{old}.xml").status_code == 404
    assert client.get(f"/rss/{new}.xml").status_code == 200


def test_deleting_a_feed_takes_its_items_and_stored_files_with_it(client, admin, settings):
    _seed_app(settings)
    feed = _subscription(client)
    _add_item(settings, feed["token"], size=1000)
    _store_thumb(settings, feed["token"], 1)

    removed = client.delete(f"/api/rss/feeds/{feed['id']}", headers=_csrf(client))

    assert removed.status_code == 200, removed.text
    assert removed.json() == {"ok": True, "items": 1, "media": 1}
    # SQLite hands the highest id to the next row, so a leftover item becomes the next
    # subscription's — that is how a brand new feed once showed another channel's posts.
    fresh = _subscription(client)
    assert fresh["id"] == feed["id"]
    assert fresh["items"] == 0
    assert client.get(f"/rss/{fresh['token']}.xml").content.count(b"<item>") == 0


def _seed_extra(settings):
    """A second channel of the same account, and a channel of another account."""
    import asyncio

    from app.db.models import Account, Source
    from app.db.session import Database

    async def run():
        database = Database(settings.db_url)
        try:
            async with database.write() as session:
                session.add(Source(account_id=1, channel_id=556, title="第二频道", username="second"))
                session.add(Account(id=2, phone="+200"))
            async with database.write() as session:
                session.add(Source(account_id=2, channel_id=999, title="别人的频道"))
        finally:
            await database.close()

    asyncio.run(run())


def test_a_subscription_can_follow_several_channels(client, admin, settings):
    _seed_app(settings)
    _seed_extra(settings)
    created = client.post("/api/rss/feeds", json={"account_id": 1, "source_ids": [1, 2]}, headers=_csrf(client))
    assert created.status_code == 201, created.text
    body = created.json()
    assert body["channel_count"] == 2
    assert {row["title"] for row in body["channels"]} == {"源频道", "第二频道"}
    # The default title names the channels instead of saying "feed 3".
    assert "2" in body["title"] and "源频道" in body["title"]

    listed = client.get("/api/rss/feeds?account_id=1").json()["feeds"]
    assert [row["channel_count"] for row in listed] == [2]
    # The list view has no per-channel rows; only the detail does.
    assert "channels" not in listed[0]


def test_the_picker_lists_the_channels_of_the_account(client, admin, settings):
    _seed_app(settings)
    _seed_extra(settings)
    feed = _subscription(client)
    rows = client.get("/api/rss/channels?account_id=1").json()["channels"]
    assert {row["title"] for row in rows} == {"源频道", "第二频道"}
    taken = {row["title"]: row["feeds"] for row in rows}
    assert taken["源频道"] == [feed["id"]]
    assert taken["第二频道"] == []
    assert [row["title"] for row in client.get("/api/rss/channels?account_id=1&q=第二").json()["channels"]] == ["第二频道"]


def test_a_subscription_cannot_follow_another_accounts_channel(client, admin, settings):
    _seed_app(settings)
    _seed_extra(settings)
    response = client.post("/api/rss/feeds", json={"account_id": 1, "source_ids": [3]}, headers=_csrf(client))
    assert response.status_code == 400
    assert "unknown channel" in response.json()["detail"]


def test_media_endpoint_refuses_an_oversized_attachment(client, admin, settings):
    _seed_app(settings)
    token = _subscription(client)["token"]
    _add_item(settings, token, size=settings.rss_media_max_bytes + 1)
    response = client.get(f"/rss/{token}/media/1/0")
    assert response.status_code == 404
    assert "larger" in response.json()["detail"]
    assert client.get(f"/rss/{token}/media/1/9").status_code == 404


def _add_item(settings, token, *, size: int, name: str | None = None):
    import asyncio

    from app.db.models import RssFeed, RssItem
    from app.db.session import Database

    entry = {"kind": "video", "size": size, "mime": "video/mp4", "msg": 1}
    if name is not None:
        entry["name"] = name

    async def run():
        database = Database(settings.db_url)
        try:
            async with database.write() as session:
                feed = await session.scalar(select(RssFeed).where(RssFeed.token == token))
                session.add(
                    RssItem(
                        feed_id=feed.id,
                        src_channel_id=555,
                        src_msg_id=1,
                        channel_title="源频道",
                        title="t",
                        text="t",
                        html="<p>t</p>",
                        media_json=[entry],
                        link="https://t.me/news/1",
                    )
                )
        finally:
            await database.close()

    asyncio.run(run())


# --- media proxy: a stale item must fail before the head -------------------


def _photo(size: int):
    """A message whose media is a real photo, so payload_size sees a file."""
    photo = types.Photo(
        id=1,
        access_hash=1,
        file_reference=b"",
        date=None,
        sizes=[types.PhotoSize(type="x", w=100, h=100, size=size)],
        dc_id=1,
    )
    return types.Message(
        id=1,
        peer_id=types.PeerChannel(555),
        date=None,
        message="",
        media=types.MessageMediaPhoto(photo=photo),
    )


class _Sender:
    """Returns exactly the bytes asked for, or raises like Telegram would."""

    def __init__(self, total: int, error: Exception | None = None):
        self.total = total
        self.error = error

    async def read_range(self, message, offset, length):
        if self.error is not None:
            raise self.error
        return b"x" * max(0, min(length, self.total - offset))


def _runtime_for(settings, message, sender):
    class _Client:
        async def get_messages(self, peer, ids):
            return message

    class _Runtimes:
        def get(self, account_id):
            return SimpleNamespace(
                account_id=account_id, settings=settings, client=_Client(), sender=sender, sources={}
            )

    return _Runtimes()


def _with_media(client, settings, message, sender):
    from app.api.deps import get_runtimes

    client.app.dependency_overrides[get_runtimes] = lambda: _runtime_for(settings, message, sender)
    return client


def test_a_link_preview_is_not_published_as_an_attachment():
    preview = SimpleNamespace(
        media=types.MessageMediaWebPage(webpage=types.WebPageEmpty(id=1)),
        photo=_photo(38833).photo,
        document=None,
        file=None,
    )
    # The feed used to announce this preview as a photo: every reader then asked for
    # /media/... and /thumb/... and got 404, which is a broken image on the page.
    assert render.media_entries(preview) == []
    assert render.media_entries(_photo(900))[0]["kind"] == "photo"


def test_payload_size_follows_what_the_message_still_carries():
    assert rss_media.payload_size(SimpleNamespace(media=object())) == 0
    assert rss_media.payload_size(_photo(900)) == 900
    document = types.MessageMediaDocument(
        document=types.Document(
            id=1, access_hash=1, file_reference=b"", date=None, mime_type="video/mp4", size=4096, dc_id=1, attributes=[]
        )
    )
    assert rss_media.payload_size(SimpleNamespace(media=document)) == 4096
    # A link preview with a picture is still not a file: Message.photo would answer for
    # it, the media object is what decides.
    preview = SimpleNamespace(media=types.MessageMediaWebPage(webpage=types.WebPageEmpty(id=1)), photo=_photo(700).photo)
    assert rss_media.payload_size(preview) == 0


def test_the_photo_size_is_the_variant_telegram_serves_not_the_biggest_one():
    # Telegram downloads the *last* entry of Photo.sizes. An earlier variant can weigh
    # more than that one, and answering with the maximum is what made a response
    # declare 72776 bytes for a 64722-byte picture and die half way through.
    photo = types.Photo(
        id=1,
        access_hash=1,
        file_reference=b"",
        date=None,
        sizes=[
            types.PhotoSize(type="m", w=320, h=180, size=72776),
            types.PhotoSizeProgressive(type="y", w=800, h=450, sizes=[20000, 40000, 64722]),
        ],
        dc_id=1,
    )
    message = types.Message(id=1, peer_id=types.PeerChannel(555), date=None, message="", media=types.MessageMediaPhoto(photo=photo))
    assert message.file.size == 72776
    assert rss_media.payload_size(message) == 64722


def test_media_endpoint_404s_when_the_channel_replaced_the_attachment(client, admin, settings):
    _seed_app(settings)
    rss_media.forget()
    token = _subscription(client)["token"]
    _add_item(settings, token, size=1000)
    gone = SimpleNamespace(photo=None, document=None, media=object())
    _with_media(client, settings, gone, _Sender(0))
    response = client.get(f"/rss/{token}/media/1/0")
    # A 200 here would be cut short by the first read and reset the reader's stream; 410
    # tells the reader the entry stays but its file is gone.
    assert response.status_code == 410, response.text
    assert "no longer available" in response.json()["detail"]


def test_media_endpoint_reports_a_dead_read_instead_of_truncating(client, admin, settings):
    _seed_app(settings)
    rss_media.forget()
    token = _subscription(client)["token"]
    _add_item(settings, token, size=1000)
    _with_media(client, settings, _photo(1000), _Sender(1000, error=ValueError("no file behind this media")))
    response = client.get(f"/rss/{token}/media/1/0")
    assert response.status_code == 502, response.text
    assert "could not be read" in response.json()["detail"]


def test_media_endpoint_streams_the_recorded_window(client, admin, settings):
    _seed_app(settings)
    rss_media.forget()
    token = _subscription(client)["token"]
    _add_item(settings, token, size=1000)
    _with_media(client, settings, _photo(1000), _Sender(1000))
    whole = client.get(f"/rss/{token}/media/1/0")
    assert whole.status_code == 200, whole.text
    assert whole.headers["content-length"] == "1000"
    assert len(whole.content) == 1000
    tail = client.get(f"/rss/{token}/media/1/0", headers={"Range": "bytes=900-999"})
    assert tail.status_code == 206
    assert tail.headers["content-range"] == "bytes 900-999/1000"
    assert len(tail.content) == 100


def test_a_chinese_attachment_name_does_not_break_the_response(client, admin, settings):
    # HTTP headers are latin-1. Writing 中文 straight into Content-Disposition raised
    # UnicodeEncodeError inside the response and turned a playable video into a 500.
    _seed_app(settings)
    rss_media.forget()
    token = _subscription(client)["token"]
    _add_item(settings, token, size=1000, name="第一集 试看.mp4")
    _with_media(client, settings, _photo(1000), _Sender(1000))
    response = client.get(f"/rss/{token}/media/1/0")
    assert response.status_code == 200, response.text
    assert len(response.content) == 1000
    disposition = response.headers["content-disposition"]
    assert disposition.isascii()
    assert "filename*=UTF-8''" in disposition
    assert "%E7%AC%AC%E4%B8%80%E9%9B%86" in disposition


def test_an_attachment_name_that_is_plain_ascii_is_quoted_as_before():
    from app.api.rss.common import _disposition

    assert _disposition("clip.mp4") == 'inline; filename="clip.mp4"'
    # A name with nothing latin-1 survives in it still needs a fallback, not a crash.
    fallback = _disposition("🎬.mp4")
    assert fallback.isascii()
    assert 'filename="file.mp4"' in fallback
    assert "filename*=UTF-8''%F0%9F%8E%AC.mp4" in fallback
    assert 'filename="attachment"' in _disposition("🎬")


# --- permanent media, wider windows and the HTTP details readers rely on ----


def _token(client, **update) -> str:
    """Provision the feed (optionally patch it) and return its token."""
    feed = _subscription(client)
    if update:
        patched = client.patch(f"/api/rss/feeds/{feed['id']}", json=update, headers=_csrf(client))
        assert patched.status_code == 200, patched.text
    return feed["token"]


def _seed_photos(settings, token, count: int, *, start: datetime = datetime(2026, 1, 1, 12, 0)):
    """Add count photo entries, oldest first; returns their item ids."""
    import asyncio

    from app.db.models import RssFeed, RssItem
    from app.db.session import Database

    async def run():
        database = Database(settings.db_url)
        ids: list[int] = []
        try:
            async with database.write() as session:
                feed = await session.scalar(select(RssFeed).where(RssFeed.token == token))
                for i in range(count):
                    item = RssItem(
                        feed_id=feed.id,
                        src_channel_id=555,
                        src_msg_id=100 + i,
                        channel_title="源频道",
                        title=f"t{i}",
                        text=f"t{i}",
                        html=f"<p>t{i}</p>",
                        media_json=[{"kind": "photo", "size": 1000, "mime": "image/jpeg", "msg": 100 + i}],
                        link=f"https://t.me/news/{100 + i}",
                        published_at=start + timedelta(hours=i),
                    )
                    session.add(item)
                    await session.flush()
                    ids.append(item.id)
        finally:
            await database.close()
        return ids

    return asyncio.run(run())


def _store_thumb(settings, token: str, item_id: int, data: bytes = b"jpeg-bytes") -> None:
    import asyncio

    from app.db.models import RssFeed
    from app.db.session import Database
    from app.rss import assets

    async def run():
        database = Database(settings.db_url)
        try:
            async with database.write() as session:
                feed = await session.scalar(select(RssFeed).where(RssFeed.token == token))
                await assets.register(
                    session,
                    url=settings.db_url,
                    settings=settings,
                    feed_id=feed.id,
                    item_id=item_id,
                    channel_id=555,
                    msg_id=100,
                    idx=0,
                    variant=assets.THUMB,
                    data=data,
                    ext="jpg",
                    mime="image/jpeg",
                )
        finally:
            await database.close()

    asyncio.run(run())


def test_a_stored_thumb_outlives_the_window_and_answers_conditional_requests(client, admin, settings):
    _seed_app(settings)
    token = _token(client)
    item_id = _seed_photos(settings, token, 1)[0]
    _store_thumb(settings, token, item_id)
    url = f"/rss/{token}/thumb/{item_id}/0"

    first = client.get(url)
    assert first.status_code == 200, first.text
    assert first.headers["content-type"] == "image/jpeg"
    # A small copy is content addressed and never rewritten, so it can be cached forever.
    assert "immutable" in first.headers["cache-control"]
    assert first.headers["etag"]
    assert first.headers["last-modified"]

    assert client.get(url, headers={"If-None-Match": first.headers["etag"]}).status_code == 304
    assert client.get(url, headers={"If-Modified-Since": first.headers["last-modified"]}).status_code == 304

    head = client.head(url)
    assert head.status_code == 200
    assert head.content == b""
    assert head.headers["content-length"] == str(len(b"jpeg-bytes"))


def test_an_incomplete_rss_path_is_a_404_not_the_app_shell(client, admin, settings):
    _seed_app(settings)
    token = _token(client)
    item_id = _seed_photos(settings, token, 1)[0]
    # /media/203 used to fall through to the SPA and answer 200 with index.html,
    # which an <img> happily renders as a broken picture.
    for path in (f"/rss/{token}/media/{item_id}", f"/rss/{token}/thumb/{item_id}", f"/rss/{token}/nope"):
        response = client.get(path)
        assert response.status_code == 404, path
        assert response.headers["content-type"].startswith("application/json"), path


def test_the_window_opens_wider_on_request(client, admin, settings):
    _seed_app(settings)
    token = _token(client, max_items=2)
    ids = _seed_photos(settings, token, 6)

    narrow = client.get(f"/rss/{token}.xml")
    assert narrow.status_code == 200
    assert narrow.text.count("<item>") == 2

    wide = client.get(f"/rss/{token}.xml?limit=6")
    assert wide.text.count("<item>") == 6

    # ?before= takes an item id or a message id and returns what is strictly older.
    # It honours the window too, so a reader catching up after downtime asks for both.
    older = client.get(f"/rss/{token}.xml?limit=6&before={ids[3]}")
    assert older.text.count("<item>") == 3
    by_message = client.get(f"/rss/{token}.xml?limit=6&before=103")
    assert by_message.text.count("<item>") == 3

    since = int(datetime(2026, 1, 1, 15, 0).replace(tzinfo=timezone.utc).timestamp())
    fresh = client.get(f"/rss/{token}.xml?limit=6&since={since}")
    assert fresh.text.count("<item>") == 3


def test_head_and_last_modified_answer_without_a_body(client, admin, settings):
    _seed_app(settings)
    token = _token(client)
    _seed_photos(settings, token, 2)

    head = client.head(f"/rss/{token}.xml")
    assert head.status_code == 200
    assert head.content == b""
    assert int(head.headers["content-length"]) > 0

    modified = client.get(f"/rss/{token}.xml").headers["last-modified"]
    assert client.get(f"/rss/{token}.xml", headers={"If-Modified-Since": modified}).status_code == 304


def test_the_health_endpoint_reports_what_the_store_holds(client, admin, settings):
    _seed_app(settings)
    token = _token(client)
    item_id = _seed_photos(settings, token, 2)[0]
    _store_thumb(settings, token, item_id)

    body = client.get(f"/rss/{token}/health").json()
    assert body["items"] == 2
    assert body["media"]["thumbs"] == 1
    assert body["media"]["files"] == 1
    assert body["retention_days"] == settings.rss_item_retention_days
    assert body["original_days"] == settings.rss_original_days
    assert body["last_item_at"]
    assert client.get(f"/rss/{token}/health").headers["cache-control"] == "no-store"


def _add_channel_item(settings, token, *, channel_id: int, msg_id: int):
    import asyncio

    from app.db.models import RssFeed, RssItem
    from app.db.session import Database

    async def run():
        database = Database(settings.db_url)
        try:
            async with database.write() as session:
                feed = await session.scalar(select(RssFeed).where(RssFeed.token == token))
                session.add(
                    RssItem(
                        feed_id=feed.id,
                        src_channel_id=channel_id,
                        src_msg_id=msg_id,
                        channel_title="频道",
                        title=f"m{msg_id}",
                        text="t",
                        html="<p>t</p>",
                        media_json=[],
                        link=f"https://t.me/c/{channel_id}/{msg_id}",
                    )
                )
        finally:
            await database.close()

    asyncio.run(run())


def test_removing_a_channel_takes_its_posts_out_of_the_document(client, admin, settings):
    _seed_app(settings)
    _seed_extra(settings)
    feed = _subscription(client)
    client.patch(f"/api/rss/feeds/{feed['id']}", json={"source_ids": [1, 2]}, headers=_csrf(client))
    _add_channel_item(settings, feed["token"], channel_id=555, msg_id=10)
    _add_channel_item(settings, feed["token"], channel_id=556, msg_id=20)
    assert client.get(f"/rss/{feed['token']}.xml").text.count("<item>") == 2

    client.patch(f"/api/rss/feeds/{feed['id']}", json={"source_ids": [1]}, headers=_csrf(client))
    body = client.get(f"/rss/{feed['token']}.xml").text
    assert "tgcopy:555:10" in body and "tgcopy:556:20" not in body
    # The counters have to agree with the document, or the page lies about the feed.
    assert client.get(f"/api/rss/feeds/{feed['id']}").json()["items"] == 1
    assert client.get(f"/rss/{feed['token']}/health").json()["items"] == 1

    # Unticking a channel must not destroy anything: adding it back restores its posts.
    client.patch(f"/api/rss/feeds/{feed['id']}", json={"source_ids": [1, 2]}, headers=_csrf(client))
    assert client.get(f"/rss/{feed['token']}.xml").text.count("<item>") == 2



def test_a_thumb_with_nothing_behind_it_is_a_blank_pixel(client, admin, settings):
    _seed_app(settings)
    token = _token(client)
    item_id = _seed_photos(settings, token, 1)[0]

    # A reader kept this address from before the entry lost its picture. A 404 here
    # stays a broken image on the page for ever; a blank pixel does not.
    response = client.get(f"/rss/{token}/thumb/{item_id}/7")
    assert response.status_code == 200
    assert response.headers["content-type"] == "image/png"
    assert response.headers["cache-control"] == "public, max-age=3600"
    assert response.content.startswith(b"\x89PNG\r\n\x1a\n")

    head = client.head(f"/rss/{token}/thumb/{item_id}/7")
    assert head.status_code == 200
    assert head.content == b""
    assert head.headers["content-length"] == str(len(response.content))


def test_a_revoked_token_is_still_a_404(client, admin, settings):
    _seed_app(settings)
    _token(client)
    response = client.get("/rss/deadbeef/thumb/1/0")
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/json")


def test_the_feed_favicon_answers_without_a_body(client, admin, settings):
    _seed_app(settings)
    # Readers ask for one beside every feed address; it used to land in the catch-all.
    response = client.get("/rss/favicon.ico")
    assert response.status_code == 204
    assert response.content == b""


def test_the_preview_shows_what_a_reader_would_get(client, admin, settings):
    """Verifying a subscription used to mean opening a reader and guessing."""
    _seed_app(settings)
    feed = _subscription(client)
    _add_item(settings, feed["token"], size=1000)

    body = client.get(f"/api/rss/feeds/{feed['id']}/preview?limit=5").json()

    assert body["shown"] == 1
    row = body["items"][0]
    assert row["title"] == "t"
    assert row["channel"] == "源频道"
    assert row["kinds"] == ["video"]
    assert row["link"] == "https://t.me/news/1"
    assert row["summary"] == "t"


def test_the_preview_of_a_new_subscription_is_empty(client, admin, settings):
    _seed_app(settings)
    feed = _subscription(client)
    body = client.get(f"/api/rss/feeds/{feed['id']}/preview").json()
    assert body == {"feed_id": feed["id"], "items": [], "shown": 0}
    assert client.get("/api/rss/feeds/9999/preview").status_code == 404


async def test_resolving_an_item_takes_the_history_budget_first():
    # A reader can ask for a hundred items in a row; each uncached one is a GetHistory.
    calls: list[str] = []

    class Client:
        async def get_messages(self, peer, ids):
            calls.append('get_messages')
            return None

    runtime = SimpleNamespace(
        account_id=1,
        sources={},
        client=Client(),
        pace_history=lambda: _record(calls),
    )
    rss_media.forget()
    assert await rss_media.resolve(runtime, 555, 7) is None
    assert calls == ['pace', 'get_messages']


async def _record(calls: list[str]) -> None:
    calls.append('pace')
