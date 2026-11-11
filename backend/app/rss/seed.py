"""Seed a feed with what its channels already published.

Items are recorded as posts arrive, so a reader that subscribes today sees an empty
feed until the next post. Seeding turns the recent past into items as well: the last
few posts of every channel the feed follows, newest first, until the window is full.

The identity of a seeded item is the channel message itself — exactly the guid a live
item gets — so a post that arrives again later is recognised instead of duplicated.
"""
from __future__ import annotations

import asyncio
import logging
from types import SimpleNamespace
from typing import Any

from sqlalchemy import func, select
from telethon import errors
from telethon.tl import types

from app.db.models import RssFeed, RssItem
from app.pipeline.ingest import _posts, _root
from app.rss import render
from app.rss import store as rss_store
from app.utils import now

log = logging.getLogger(__name__)


def _peer(channel_id: int, access_hash: int | None) -> types.InputPeerChannel:
    return types.InputPeerChannel(channel_id=int(channel_id), access_hash=int(access_hash or 0))


async def _resolve(client: Any, runtime: Any, channel_id: int, access_hash: int | None = None) -> Any:
    """A peer Telegram will accept for this channel.

    The access hash is what makes a private channel readable; it is cached on the row
    that first saw the channel, and falls back to a full entity lookup.
    """
    if access_hash:
        return _peer(channel_id, access_hash)
    cached = getattr(runtime, "sources", {}).get(channel_id) if runtime is not None else None
    if cached is not None and getattr(cached, "access_hash", None):
        return _peer(channel_id, cached.access_hash)
    return await client.get_entity(types.PeerChannel(int(channel_id)))


def _values(
    root: Any, post: list[Any], *, channel_id: int, channel_title: str, username: str | None
) -> dict[str, Any]:
    text = getattr(root, "message", "") or ""
    media: list[dict] = []
    for message in post:
        for entry in render.media_entries(message):
            media.append({**entry, "msg": int(getattr(message, "id", 0) or 0)})
    return {
        "channel_id": int(channel_id),
        "msg_id": int(getattr(root, "id", 0) or 0),
        "grouped_id": getattr(root, "grouped_id", None),
        "channel_title": channel_title or "",
        "text": text,
        "html": render.html_text(root),
        "media": media,
        "link": rss_store.deep_link(
            SimpleNamespace(channel_id=channel_id, username=username), int(getattr(root, "id", 0) or 0)
        ),
        "published": rss_store.published_at(getattr(root, "date", None)),
    }


#: Telegram throttles bursts of history reads; a short wait is cheaper than giving up.
FLOOD_WAIT_LIMIT = 45.0

#: Pause between channels when the account has no pacer to borrow. A feed over 36
#: channels used to fire 36 history requests back to back and collect a FloodWait
#: for its trouble; the account's history pacer does the spacing when it is there.
CHANNEL_PAUSE = 0.4


async def _with_flood(func: Any, *args: Any, **kwargs: Any) -> Any:
    for attempt in range(3):
        try:
            return await func(*args, **kwargs)
        except errors.FloodError as exc:
            seconds = float(getattr(exc, "seconds", 0) or 0)
            if attempt == 2 or seconds > FLOOD_WAIT_LIMIT:
                raise
            log.info("rss seed: Telegram asked for %ss, waiting it out", seconds)
            await asyncio.sleep(seconds + 0.5)
    raise AssertionError("unreachable")


async def _mark_seeded(db: Any, feed_id: int) -> None:
    async with db.write() as session:
        stored = await session.get(RssFeed, feed_id)
        if stored is not None:
            stored.seeded_at = now()


async def seed_feed(db: Any, runtime: Any, feed: RssFeed, settings: Any, *, limit: int | None = None) -> dict:
    """Fill the feed window from the recent past of its channels.

    Returns what it did, so the API can answer "how much did that just add?".
    """
    result = {"channels": 0, "items": 0}
    client = getattr(runtime, "client", None) if runtime is not None else None
    if client is None:
        return result
    # The caller may hand us a detached row from an older session (the API loads the
    # feed, then seeds), so read the window and the current size from the database.
    async with db.read() as session:
        row = await session.get(RssFeed, feed.id)
        channels = await rss_store.channels_of(session, feed.id)
        # Only the posts of the channels this feed follows may fill its window. An item
        # left behind by a deleted subscription (or by a channel that was removed since)
        # would otherwise look like a full window, and the feed would never ask Telegram
        # for its own history.
        existing = await rss_store.count_items(
            session, feed.id, channels=[channel.channel_id for channel in channels]
        )
        # Where each channel's history already stops in this feed. Seeding reads
        # *below* that point: reading the newest messages again would only re-find what
        # is already stored and the window would never fill.
        oldest = {
            int(channel_id): int(msg_id)
            for channel_id, msg_id in (
                await session.execute(
                    select(RssItem.src_channel_id, func.min(RssItem.src_msg_id))
                    .where(RssItem.feed_id == feed.id)
                    .group_by(RssItem.src_channel_id)
                )
            ).all()
        }
    if row is None or not channels:
        return result
    cap = int(row.max_items or settings.rss_default_max_items)
    target = min(int(limit or settings.rss_seed_limit), cap)
    want = max(0, target - existing)
    if want == 0:
        await _mark_seeded(db, feed.id)
        return result
    # Spread the window over the channels instead of asking each for the whole of it:
    # the feed shows the newest posts across all of them, and 36 channels x 50 posts is
    # a flood of history requests for a window of 50.
    per_channel = max(3, min(50, (want + len(channels) - 1) // len(channels) + 2))
    # Read more messages than posts wanted: an album is up to ten messages carrying one
    # caption, so a read of exactly `want` messages can come back with a tenth of the
    # window and leave a single-channel feed half empty.
    read_limit = min(200, per_channel * 3 + 10)

    picked: list[tuple[Any, dict[str, Any]]] = []
    for source in channels:
        # One GetHistory per channel, back to back: a feed of 36 channels is the same
        # burst shape the catch-up sweep had before it got a pacer of its own.
        pace = getattr(runtime, "pace_history", None)
        if pace is not None:
            await pace()
        try:
            peer = await _resolve(client, runtime, source.channel_id, source.access_hash)
            below = oldest.get(int(source.channel_id))
            history = await _with_flood(
                client.get_messages, peer, limit=read_limit, **({"max_id": below} if below else {})
            )
        except errors.FloodError as exc:
            # The window belongs to the account, not to this feed: telling the runtime
            # parks catch-up and backfill too, instead of leaving them to extend it.
            seconds = float(getattr(exc, "seconds", 0) or 0)
            note = getattr(runtime, "note_history_flood", None)
            if seconds and note is not None:
                note(seconds)
            log.warning("rss seed: channel %s asked for %ss, giving up on it", source.channel_id, seconds)
            continue
        except Exception as exc:  # one unreadable channel must not cost the whole seed
            log.warning("rss seed: channel %s could not be read: %s", source.channel_id, exc)
            continue
        result["channels"] += 1
        for post in _posts(list(history or [])):
            values = _values(
                _root(post),
                post,
                channel_id=source.channel_id,
                channel_title=source.title,
                username=source.username,
            )
            picked.append((values["published"], values))
        if pace is None:
            await asyncio.sleep(CHANNEL_PAUSE)

    picked.sort(key=lambda row: row[0], reverse=True)
    async with db.write() as session:
        stored = await session.get(RssFeed, feed.id)
        if stored is None:  # pragma: no cover - the caller just loaded it
            return result
        for _, values in picked:
            if result["items"] >= want:
                break
            if await rss_store.add_item(session, stored, url=db.url, **values) is not None:
                result["items"] += 1
        stored.seeded_at = now()
    if result["items"]:
        log.info(
            "feed %s: seeded %s item(s) from %s of %s channel(s)",
            feed.id,
            result["items"],
            result["channels"],
            len(channels),
        )
    return result
