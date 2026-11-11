"""RSS retention: entries by date, originals by age and budget, files by reference."""
from __future__ import annotations

import time
from datetime import datetime, timedelta

from app.db.models import RssFeed, RssItem, RssMedia
from app.rss import assets
from app.rss import retention as rss_retention
from sqlalchemy import select


async def _seed(db, settings, *, days_old: list[int]) -> list[int]:
    from app.db.models import Account, Destination, Route, Source

    async with db.write() as session:
        session.add(Account(phone="+10000000001"))
    async with db.write() as session:
        session.add(Source(account_id=1, channel_id=555, title="源频道"))
        session.add(Destination(account_id=1, channel_id=777, title="目标频道"))
    async with db.write() as session:
        session.add(Route(account_id=1, source_id=1, destination_id=1, mode="forward"))
    async with db.write() as session:
        session.add(
            RssFeed(route_id=1, account_id=1, token="t" * 32, title="源 → 目标", max_items=50, seeded_at=datetime.now())
        )
    async with db.write() as session:
        feed = await session.scalar(select(RssFeed))
        ids = []
        for offset, age in enumerate(days_old):
            item = RssItem(
                feed_id=feed.id,
                src_channel_id=555,
                src_msg_id=100 + offset,
                channel_title="源频道",
                title=f"t{offset}",
                text="t",
                html="<p>t</p>",
                media_json=[],
                link="https://t.me/news/1",
                published_at=datetime.now() - timedelta(days=age),
                # Retention needs both clocks: an old post that arrived today is
                # kept, so a fixture that means "old entry" ages the arrival too.
                created_at=datetime.now() - timedelta(days=age),
            )
            session.add(item)
            await session.flush()
            ids.append(item.id)
        feed_id = feed.id
    return feed_id, ids


async def test_prune_once_drops_old_entries_and_their_originals(db, settings):
    settings.rss_item_retention_days = 30
    settings.rss_original_days = 15
    feed_id, ids = await _seed(db, settings, days_old=[40, 40, 40, 1])

    async with db.write() as session:
        # One original on an old entry, one on the fresh entry: only the old one goes.
        for item_id, expires in ((ids[0], datetime.now() - timedelta(days=1)), (ids[3], datetime.now() + timedelta(days=9))):
            await assets.register(
                session,
                url=db.url,
                settings=settings,
                feed_id=feed_id,
                item_id=item_id,
                channel_id=555,
                msg_id=100,
                idx=0,
                variant=assets.ORIG,
                data=b"o" * 500,
                ext="jpg",
                mime="image/jpeg",
                expires_at=expires,
            )
            await assets.register(
                session,
                url=db.url,
                settings=settings,
                feed_id=feed_id,
                item_id=item_id,
                channel_id=555,
                msg_id=100,
                idx=0,
                variant=assets.THUMB,
                data=b"t" * 50,
                ext="jpg",
                mime="image/jpeg",
            )

    stats = await rss_retention.prune_once(db, settings)

    assert stats["items"] == 3
    # The deleted entry's two rows follow it: its URL cannot resolve any more, so the
    # files would only fill the disk. Expiry by date is covered in test_rss_assets.
    assert stats["orphans"] == 2
    assert stats["expired"] == 0
    async with db.read() as session:
        left = (await session.scalars(select(RssItem))).all()
        media = (await session.scalars(select(RssMedia))).all()
    assert [item.id for item in left] == [ids[3]]
    # The fresh entry keeps both of its objects, which is what a reader sees inline.
    assert sorted((row.item_id, row.variant) for row in media) == [
        (ids[3], assets.ORIG),
        (ids[3], assets.THUMB),
    ]


async def test_prune_once_does_nothing_when_feeds_are_off(db, settings):
    settings.rss_enabled = False
    await _seed(db, settings, days_old=[400])
    stats = await rss_retention.prune_once(db, settings)
    assert stats["items"] == 0
    async with db.read() as session:
        assert len((await session.scalars(select(RssItem))).all()) == 1


async def test_prune_once_sweeps_files_no_row_points_at(db, settings):
    await _seed(db, settings, days_old=[1])
    _digest, orphan = assets.write_object(settings, b"abandoned", "jpg")
    old = time.time() - assets.ORPHAN_GRACE - 60
    import os

    os.utime(orphan, (old, old))

    stats = await rss_retention.prune_once(db, settings)

    assert stats["files"] == 1
    assert not orphan.exists()
