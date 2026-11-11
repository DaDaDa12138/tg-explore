"""RSS warmer: new items are captured while the message still exists."""
from __future__ import annotations

import asyncio
import io
from datetime import datetime
from types import SimpleNamespace

from app.db.models import Account, Destination, Route, RssFeed, RssItem, Source
from app.rss import assets
from app.rss import media as rss_media
from app.rss import warm as rss_warm
from PIL import Image
from sqlalchemy import select
from telethon.tl import types


def _jpeg(width: int = 800, height: int = 600) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (width, height), (30, 90, 160)).save(buffer, format="JPEG", quality=85)
    return buffer.getvalue()


def _runtime(data: bytes):
    photo = types.Photo(
        id=1, access_hash=1, file_reference=b"", date=None, sizes=[types.PhotoSize(type="x", w=800, h=600, size=len(data))], dc_id=1
    )
    message = types.Message(
        id=100, peer_id=types.PeerChannel(555), date=None, message="", media=types.MessageMediaPhoto(photo=photo)
    )

    class _Client:
        async def get_messages(self, peer, ids):
            return message

    class _Sender:
        reads = 0

        async def read_range(self, message, offset, length):
            _Sender.reads += 1
            return data[offset : offset + length]

    return SimpleNamespace(account_id=1, client=_Client(), sender=_Sender(), sources={555: SimpleNamespace(access_hash=1)})


class _Runtimes:
    def __init__(self, runtime):
        self.runtime = runtime

    def get(self, account_id):
        return self.runtime if account_id == 1 else None


async def _seed(db, data: bytes):
    async with db.write() as session:
        session.add(Account(phone="+10000000001"))
    async with db.write() as session:
        session.add(Source(account_id=1, channel_id=555, title="源频道"))
        session.add(Destination(account_id=1, channel_id=777, title="目标频道"))
    async with db.write() as session:
        session.add(Route(account_id=1, source_id=1, destination_id=1, mode="forward"))
    async with db.write() as session:
        session.add(RssFeed(route_id=1, account_id=1, token="w" * 32, title="源 → 目标", seeded_at=datetime.now()))
    async with db.write() as session:
        feed = await session.scalar(select(RssFeed))
        item = RssItem(
            feed_id=feed.id,
            src_channel_id=555,
            src_msg_id=100,
            channel_title="源频道",
            title="t",
            text="t",
            html="<p>t</p>",
            media_json=[{"kind": "photo", "size": len(data), "mime": "image/jpeg", "msg": 100, "w": 800, "h": 600}],
            link="https://t.me/news/100",
        )
        session.add(item)
        await session.flush()
        return feed, item


async def _drain(warmer: rss_warm.Warmer, *, timeout: float = 5.0) -> None:
    deadline = asyncio.get_running_loop().time() + timeout
    while warmer.pending() and asyncio.get_running_loop().time() < deadline:
        await asyncio.sleep(0.01)


async def test_the_warmer_stores_a_new_item_without_anyone_asking(db, settings):
    rss_media.forget()
    data = _jpeg()
    feed, item = await _seed(db, data)
    warmer = rss_warm.Warmer(settings, db, _Runtimes(_runtime(data)))
    warmer.start()
    try:
        warmer.submit(1, 1, feed.id, item.id)
        await _drain(warmer)
    finally:
        await warmer.stop()

    async with db.read() as session:
        thumb = await assets.slot(session, feed.id, item.id, 0, assets.THUMB)
        orig = await assets.slot(session, feed.id, item.id, 0, assets.ORIG)
    assert thumb is not None and orig is not None
    assert assets.read(orig, settings) == data


async def test_the_warmer_skips_an_item_whose_account_is_offline(db, settings):
    rss_media.forget()
    data = _jpeg()
    feed, item = await _seed(db, data)
    warmer = rss_warm.Warmer(settings, db, _Runtimes(None))
    warmer.start()
    try:
        warmer.submit(1, 1, feed.id, item.id)
        await _drain(warmer)
    finally:
        await warmer.stop()

    async with db.read() as session:
        assert await assets.slot(session, feed.id, item.id, 0, assets.THUMB) is None


async def test_the_module_hook_is_a_no_op_without_a_warmer():
    rss_warm.set_warmer(None)
    # The ingest path calls this unconditionally; a missing warmer must not raise.
    rss_warm.submit_items(1, 1, SimpleNamespace(id=1), [])
