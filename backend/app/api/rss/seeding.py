"""Background seeding of a feed from its channels, and its retry state."""
from __future__ import annotations

import asyncio
import logging
import time

from app.config import Settings
from app.db.models import RssFeed
from app.db.session import Database
from app.rss import seed as rss_seed
from app.rss import store as rss_store
from app.rss import warm
from app.telegram.runtime import RuntimeManager

log = logging.getLogger(__name__)
from app.api.rss.common import _SEED_RETRY, _SEEDING, SEED_RETRY_SECONDS


async def _warm_feed(db: Database, feed: RssFeed, settings: Settings, limit: int) -> None:
    async with db.read() as session:
        channels = await rss_store.own_channel_ids(session, feed.id)
        items = await rss_store.items(session, feed.id, limit=limit, channels=channels)
    warm.submit_items(feed.account_id, int(feed.route_id or 0), feed, items)


async def _background_seed(db: Database, runtimes: RuntimeManager, feed_id: int, settings: Settings) -> None:
    try:
        async with db.read() as session:
            feed = await session.get(RssFeed, feed_id)
        runtime = runtimes.get(feed.account_id) if feed is not None else None
        if feed is None or runtime is None or runtime.client is None:
            return
        await rss_seed.seed_feed(db, runtime, feed, settings)
        await _warm_feed(db, feed, settings, int(settings.rss_seed_limit))
    except Exception as exc:  # a background walk must not raise anywhere
        log.info("rss background seed for feed %s failed: %s", feed_id, exc)
        _SEED_RETRY[feed_id] = time.monotonic() + SEED_RETRY_SECONDS
    finally:
        _release_seed(feed_id)


def _release_seed(feed_id: int) -> None:
    if _SEEDING.get(feed_id) is asyncio.current_task():
        _SEEDING.pop(feed_id, None)


def _schedule_seed(db: Database, runtimes: RuntimeManager, feed: RssFeed, settings: Settings) -> None:
    if not getattr(settings, "rss_auto_seed", True) or feed.id in _SEEDING:
        return
    if time.monotonic() < _SEED_RETRY.get(feed.id, 0.0):
        return
    _SEEDING[feed.id] = asyncio.create_task(_background_seed(db, runtimes, feed.id, settings))


def _window(feed: RssFeed, settings: Settings, limit: int | None) -> int:
    cap = max(1, int(settings.rss_feed_limit_max))
    wanted = int(limit) if limit else int(feed.max_items)
    return max(1, min(wanted, cap))
