"""Repairing items whose media list names a file that does not exist."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

from app.db.models import Account, RssFeed, RssItem, RssMedia, Source
from app.db.session import Database
from app.rss import repair
from sqlalchemy import select
from telethon.tl import types


def _photo(size: int = 900):
    return types.Photo(
        id=1,
        access_hash=1,
        file_reference=b"",
        date=None,
        sizes=[types.PhotoSize(type="x", w=100, h=100, size=size)],
        dc_id=2,
    )


def _real_photo(message_id: int):
    return types.Message(
        id=message_id,
        peer_id=types.PeerChannel(555),
        date=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        message="picture",
        media=types.MessageMediaPhoto(photo=_photo()),
    )


def _preview(message_id: int):
    """A text post whose link preview carries a picture - no file to download."""
    return types.Message(
        id=message_id,
        peer_id=types.PeerChannel(555),
        date=datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc),
        message="首列普速综合检测列车投入运用",
        media=types.MessageMediaWebPage(webpage=types.WebPageEmpty(id=1)),
    )


class _Client:
    def __init__(self, messages):
        self.messages = messages
        self.calls: list[list[int]] = []

    async def get_messages(self, peer, ids=None, limit=None):
        self.calls.append(list(ids or []))
        return [self.messages.get(int(i)) for i in ids or []]


async def _seed(db: Database) -> RssFeed:
    async with db.write() as session:
        session.add(Account(id=1, phone="+100", session_enc="x"))
        source = Source(account_id=1, channel_id=555, title="源频道", access_hash=7)
        session.add(source)
        await session.flush()
        feed = RssFeed(account_id=1, token="a" * 32, enabled=True, title="t", max_items=50)
        session.add(feed)
        await session.flush()
        return feed


def _item(feed: RssFeed, message_id: int, media: list[dict]) -> RssItem:
    return RssItem(
        feed_id=feed.id,
        src_channel_id=555,
        src_msg_id=message_id,
        channel_title="源频道",
        title="t",
        text="t",
        html="<p>t</p>",
        media_json=media,
        link=f"https://t.me/c/555/{message_id}",
    )


async def _run(db: Database, feed: RssFeed, messages: dict) -> tuple[dict, list[RssItem], list[RssMedia]]:
    runtime = SimpleNamespace(
        client=_Client(messages), sources={555: SimpleNamespace(access_hash=7)}, account_id=1
    )
    result = await repair.repair_feed(db, runtime, feed, SimpleNamespace())
    async with db.read() as session:
        items = list(
            (await session.scalars(select(RssItem).where(RssItem.feed_id == feed.id).order_by(RssItem.id))).all()
        )
        rows = list((await session.scalars(select(RssMedia).where(RssMedia.feed_id == feed.id))).all())
    return result, items, rows


async def test_a_preview_that_was_recorded_as_a_photo_loses_its_attachment(db):
    feed = await _seed(db)
    bogus = [{"kind": "photo", "mime": "image/jpeg", "size": 38833, "msg": 843, "name": None}]
    async with db.write() as session:
        session.add(_item(feed, 843, bogus))
        session.add(
            _item(
                feed,
                844,
                [
                    {
                        "kind": "photo",
                        "mime": "image/jpeg",
                        "size": 900,
                        "w": 100,
                        "h": 100,
                        "name": None,
                        "duration": 0,
                        "thumb": True,
                        "msg": 844,
                    }
                ],
            )
        )
        session.add(
            RssMedia(
                feed_id=feed.id,
                item_id=1,
                src_channel_id=555,
                src_msg_id=843,
                idx=0,
                variant="thumb",
                sha1="b" * 40,
                ext="jpg",
                mime="image/jpeg",
                size=16929,
            )
        )

    result, items, rows = await _run(db, feed, {843: _preview(843), 844: _real_photo(844)})

    assert result == {"items": 2, "changed": 1, "dropped": 1}
    assert items[0].media_json == []
    # The real photo keeps its entry: only the message can tell the two apart.
    assert items[1].media_json[0]["kind"] == "photo"
    # A slot whose index no longer exists would keep its object alive for ever.
    assert [row.item_id for row in rows] == []


async def test_a_message_that_is_gone_keeps_what_was_recorded(db):
    feed = await _seed(db)
    kept = [{"kind": "photo", "mime": "image/jpeg", "size": 900, "msg": 900}]
    async with db.write() as session:
        session.add(_item(feed, 900, kept))

    result, items, _rows = await _run(db, feed, {})

    assert result == {"items": 0, "changed": 0, "dropped": 0}
    assert items[0].media_json == kept


async def test_a_repair_with_nothing_to_do_reads_nothing(db):
    feed = await _seed(db)
    async with db.write() as session:
        session.add(_item(feed, 901, []))

    runtime = SimpleNamespace(client=_Client({}), sources={}, account_id=1)
    assert await repair.repair_feed(db, runtime, feed, SimpleNamespace()) == {
        "items": 0,
        "changed": 0,
        "dropped": 0,
    }
