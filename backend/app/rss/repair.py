"""Rewrite items whose media list describes something that is not a file.

A link preview carries a picture, and Telethon's Message.photo answers for it, so
early items were recorded with a photo that has no file behind it. The feed then
announced an attachment, the reader asked for it, and the store could only answer
404 - a broken image on every reader that keeps no cache of its own.

Only Telegram can tell a preview from a photo, so this pass re-reads the messages
behind the items of one feed and rewrites the list when it changed. It is safe to
run again: an item whose list already matches is left alone, and a slot whose index
no longer exists is dropped so its object can be swept.
"""
from __future__ import annotations

import logging
from typing import Any

from sqlalchemy import delete, select

from app.db.models import RssFeed, RssItem, RssMedia
from app.db.session import Database
from app.rss import render, warm
from app.rss.seed import _resolve, _with_flood

log = logging.getLogger(__name__)

#: One history request per hundred ids; a feed with 600 items needs six.
BATCH = 100

#: A repair that takes longer than this is a repair nobody waits for.
MAX_ITEMS = 2000


async def repair_feed(db: Database, runtime: Any, feed: RssFeed, settings: Any) -> dict[str, int]:
    """Re-read the messages of one feed and fix the media list of each item."""
    client = getattr(runtime, "client", None)
    if client is None:
        return {"items": 0, "changed": 0, "dropped": 0}

    async with db.read() as session:
        rows = list(
            (await session.scalars(select(RssItem).where(RssItem.feed_id == feed.id).order_by(RssItem.id))).all()
        )
    wanted = [row for row in rows if row.media_json][:MAX_ITEMS]
    if not wanted:
        return {"items": 0, "changed": 0, "dropped": 0}

    by_channel: dict[int, list[RssItem]] = {}
    for row in wanted:
        by_channel.setdefault(int(row.src_channel_id), []).append(row)

    fixed: dict[int, list[dict]] = {}
    scanned = 0
    for channel_id, items in by_channel.items():
        cached = getattr(runtime, "sources", {}).get(channel_id)
        try:
            peer = await _resolve(client, runtime, channel_id, getattr(cached, "access_hash", None))
        except Exception as exc:  # a channel we cannot address is a channel we skip
            log.warning("rss repair: cannot resolve channel %s: %s", channel_id, exc)
            continue
        for start in range(0, len(items), BATCH):
            batch = items[start : start + BATCH]
            ids = [int(item.src_msg_id) for item in batch]
            try:
                messages = await _with_flood(client.get_messages, peer, ids=ids)
            except Exception as exc:
                log.warning("rss repair: reading %s message(s) of %s failed: %s", len(ids), channel_id, exc)
                continue
            found = {int(getattr(message, "id", 0)): message for message in messages or [] if message is not None}
            for item in batch:
                message = found.get(int(item.src_msg_id))
                if message is None:
                    # The post is gone: its list stays as recorded, the store still
                    # answers for whatever was already downloaded.
                    continue
                scanned += 1
                # The recorded list carries the message id of each attachment (an
                # album spreads its files over several messages), so compare like
                # with like instead of rewriting every item on every pass.
                entries = [
                    {**entry, "msg": int(getattr(message, "id", 0) or 0)}
                    for entry in render.media_entries(message)
                ]
                if entries != (item.media_json or []):
                    fixed[item.id] = entries

    if not fixed:
        return {"items": scanned, "changed": 0, "dropped": 0}

    dropped = 0
    repaired: list[RssItem] = []
    async with db.write() as session:
        for item_id, entries in fixed.items():
            item = await session.get(RssItem, item_id)
            if item is None:
                continue
            item.media_json = entries
            if not entries:
                # Nothing is left to serve, so the slots go too: an index that no
                # longer exists would keep its object alive forever.
                dropped += 1
                await session.execute(
                    delete(RssMedia).where(RssMedia.feed_id == feed.id, RssMedia.item_id == item_id)
                )
            else:
                repaired.append(item)

    if repaired:
        warm.submit_items(feed.account_id, int(feed.route_id or 0), feed, repaired)
    log.info(
        "rss feed %s: repaired %s of %s item(s), %s had no file behind them",
        feed.id,
        len(fixed),
        scanned,
        dropped,
    )
    return {"items": scanned, "changed": len(fixed), "dropped": dropped}
