"""Feed storage: subscriptions, items, retention.

A subscription follows a set of channels and owes nothing to the forwarding rules: the
same post is recorded once for every feed that follows the channel, whether or not a
rule wanted it. Every write happens inside the caller's `db.write()` session, so an
item and the delivery it describes are committed together.
"""
from __future__ import annotations

import logging
import secrets
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable, Sequence

from sqlalchemy import delete, func, select

from app.db.models import RssFeed, RssFeedSource, RssItem, RssMedia, Source
from app.db.upsert import insert_ignore
from app.rss import render
from app.utils import now

log = logging.getLogger(__name__)

#: Origins that belong in a feed. A backfill replays months of history and would
#: drown a subscriber; the explicit "fill" button uses its own origin for the same
#: reason.
FEED_ORIGINS = ("live", "catchup", "rss_fill")


def new_token() -> str:
    return secrets.token_hex(16)


def feed_url(base: str, token: str) -> str:
    return f"{base}/rss/{token}.xml"


def default_title(channels: Sequence[Any]) -> str:
    """A name an operator can recognise: the channel itself, or how many it covers."""
    titles = [str(getattr(row, "title", "") or "").strip() for row in channels]
    titles = [title for title in titles if title]
    if not titles:
        return "未命名订阅"
    if len(titles) == 1:
        return titles[0][:255]
    return f"{titles[0][:80]} 等 {len(titles)} 个频道"


def deep_link(source: Any, msg_id: int) -> str:
    username = (getattr(source, "username", None) or "").strip().lstrip("@")
    if username:
        return f"https://t.me/{username}/{msg_id}"
    return f"https://t.me/c/{getattr(source, 'channel_id', 0)}/{msg_id}"


async def feeds_for_source(session, source_id: int) -> list[RssFeed]:
    """Enabled feeds that follow this channel.

    A subscription is a set of channels, not an attribute of a rule: the hot path asks
    "who reads this channel" once per post, and the same channel may feed several
    subscriptions (a public summary and a private one).
    """
    stmt = (
        select(RssFeed)
        .join(RssFeedSource, RssFeedSource.feed_id == RssFeed.id)
        .where(RssFeedSource.source_id == int(source_id), RssFeed.enabled.is_(True))
        .order_by(RssFeed.id)
    )
    return list((await session.scalars(stmt)).all())


async def channels_of(session, feed_id: int) -> list[Source]:
    stmt = (
        select(Source)
        .join(RssFeedSource, RssFeedSource.source_id == Source.id)
        .where(RssFeedSource.feed_id == int(feed_id))
        .order_by(Source.title)
    )
    return list((await session.scalars(stmt)).all())


async def channel_counts(session, feed_ids: Iterable[int]) -> dict[int, int]:
    ids = [int(feed_id) for feed_id in feed_ids]
    if not ids:
        return {}
    rows = await session.execute(
        select(RssFeedSource.feed_id, func.count())
        .where(RssFeedSource.feed_id.in_(ids))
        .group_by(RssFeedSource.feed_id)
    )
    return {int(feed_id): int(count) for feed_id, count in rows.all()}


async def set_channels(session, feed: RssFeed, source_ids: Iterable[int]) -> list[int]:
    """Make the feed follow exactly these channels. Returns the ids it now follows."""
    wanted = sorted({int(source_id) for source_id in source_ids})
    rows = list((await session.scalars(select(RssFeedSource).where(RssFeedSource.feed_id == feed.id))).all())
    have = {row.source_id: row for row in rows}
    for source_id in wanted:
        if source_id not in have:
            session.add(RssFeedSource(feed_id=feed.id, source_id=source_id))
    for source_id, row in have.items():
        if source_id not in wanted:
            await session.delete(row)
    # The caller usually counts channels in the same session right after this.
    await session.flush()
    return wanted


async def create_feed(
    session,
    *,
    url: str,
    account_id: int,
    source_ids: Iterable[int],
    title: str = "",
    description: str = "",
    language: str = "zh-CN",
    max_items: int = 50,
) -> RssFeed:
    """A subscription over a set of channels, with no rule behind it.

    `route_id` stays NULL: a feed reads the channel itself, so it keeps working when
    the forwarding rules are paused, deleted, or never existed.
    """
    row = RssFeed(
        route_id=None,
        account_id=int(account_id),
        token=new_token(),
        enabled=True,
        title=(title or "").strip() or "未命名订阅",
        description=description or "",
        language=language or "zh-CN",
        max_items=int(max_items),
        include_media=True,
        media_max_bytes=50 * 1024 * 1024,
        block_ads=True,
        fetch_count=0,
    )
    session.add(row)
    await session.flush()
    await set_channels(session, row, source_ids)
    log.info("rss feed %s created over %s channel(s)", row.id, len(list(source_ids)))
    return row


def published_at(value: Any) -> datetime:
    if isinstance(value, datetime):
        if value.tzinfo is not None:
            return value.astimezone(timezone.utc).replace(tzinfo=None)
        return value
    return now()


async def record_post(
    session,
    source: Any,
    kept: Sequence[Any],
    root: Any,
    origin: str,
    feed: RssFeed | None,
    *,
    url: str,
) -> list[RssItem]:
    """Store one post (with the messages that actually made it through the filter).

    Returns the item that now represents the post — empty when the post was already in
    the feed, or when the feed does not take this origin. The caller warms its media.
    """
    if feed is None or not feed.enabled or origin not in FEED_ORIGINS or not kept:
        return []
    text = getattr(root, "message", "") or ""
    media: list[dict] = []
    for message in kept:
        for entry in render.media_entries(message):
            media.append({**entry, "msg": int(getattr(message, "id", 0) or 0)})
    item = await add_item(
        session,
        feed,
        url=url,
        channel_id=int(getattr(source, "channel_id", 0) or 0),
        msg_id=int(getattr(root, "id", 0) or 0),
        grouped_id=getattr(root, "grouped_id", None),
        channel_title=getattr(source, "title", None) or "",
        text=text,
        html=render.html_text(root),
        media=media,
        link=deep_link(source, int(getattr(root, "id", 0) or 0)),
        published=published_at(getattr(root, "date", None)),
    )
    return [item] if item is not None else []


async def add_item(
    session,
    feed: RssFeed,
    *,
    url: str,
    channel_id: int,
    msg_id: int,
    grouped_id: Any = None,
    channel_title: str = "",
    text: str = "",
    html: str = "",
    media: list[dict] | None = None,
    link: str = "",
    published: datetime | None = None,
) -> RssItem | None:
    """Insert one item; the unique index makes repeats free.

    Shared by the live path and by seeding, so a post seeded from the destination and
    the same post recorded live cannot both land in one feed. A repeat that carries
    different text is an edit: the item is updated in place, because the guid is the
    message identity and must not change.

    Returns the row when something happened (inserted or edited) and None when the item
    was already there unchanged, so callers can count what is actually new.
    """
    stamp = published or now()
    stmt = (
        insert_ignore(
            url,
            RssItem,
            {
                "feed_id": feed.id,
                "src_channel_id": int(channel_id or 0),
                "src_msg_id": int(msg_id or 0),
                "grouped_id": grouped_id,
                "channel_title": (channel_title or "")[:255],
                "title": render.item_title(text, media or [], stamp)[:255],
                "text": text or "",
                "html": html or "",
                "media_json": media or None,
                "link": (link or "")[:512],
                "published_at": stamp,
            },
        )
        .returning(RssItem.id)
    )
    inserted = (await session.execute(stmt)).scalar_one_or_none()
    if inserted is not None:
        return await session.get(RssItem, inserted)
    existing = await session.scalar(
        select(RssItem).where(
            RssItem.feed_id == feed.id,
            RssItem.src_channel_id == int(channel_id or 0),
            RssItem.src_msg_id == int(msg_id or 0),
        )
    )
    if existing is None:
        return None
    title = render.item_title(text, media or [], stamp)[:255]
    # Only what a reader sees counts as an edit. The HTML is derived from the same text
    # and the media list is rebuilt on every pass, so a richer rendering of an unchanged
    # post must not look like the channel rewrote it.
    edited = (existing.text, existing.title) != (text or "", title)
    if (existing.html, existing.media_json) != (html or "", media or None):
        existing.html = html or ""
        existing.media_json = media or None
    if not edited:
        return None
    existing.text = text or ""
    existing.title = title
    existing.edited_at = now()
    log.debug("feed %s: item %s edited at the source", feed.id, existing.id)
    return existing


async def prune_items(session, days: int, *, at: datetime | None = None) -> int:
    """Drop items older than `days` by the date of the message, not by arrival order.

    The feed shows the newest `max_items` on its own; retention is a separate question
    about how long a reader may still come back for an old post. Keeping the two apart
    is what lets `/thumb/` URLs outlive the window.

    Two clocks have to expire, not one. The message date alone would empty a feed that
    follows a channel which has been quiet for a year: the seeding pass reads the last
    50 posts, all of them older than the window, and the next sweep drops every one of
    them -- the reader subscribes to a feed that is empty and stays empty. The arrival
    date keeps `days` of history from the moment the item was recorded.
    """
    if days <= 0:
        return 0
    cutoff = (at or now()) - timedelta(days=days)
    result = await session.execute(
        delete(RssItem).where(RssItem.published_at < cutoff, RssItem.created_at < cutoff)
    )
    removed = int(result.rowcount or 0)
    if removed:
        log.info("rss: dropped %s item(s) older than %s day(s)", removed, days)
    return removed


async def items(
    session,
    feed_id: int,
    limit: int | None = None,
    *,
    before: int | None = None,
    since: datetime | None = None,
    order: str = "desc",
    channels: Sequence[int] | None = None,
) -> list[RssItem]:
    """Read a feed window.

    `before` is a cursor a reader can hold on to: it is either an item id or the
    source message id the item was made from, and it always means "strictly older than
    that one", so paging back cannot repeat or skip a post.

    `channels` keeps the document equal to the channels the subscription follows right
    now: a channel that was removed leaves its posts behind (their links must keep
    working) but they are not this feed's history any more.
    """
    stmt = select(RssItem).where(RssItem.feed_id == feed_id)
    if channels is not None:
        stmt = stmt.where(RssItem.src_channel_id.in_([int(channel) for channel in channels]))
    if since is not None:
        stmt = stmt.where(RssItem.published_at >= since)
    if before is not None:
        scope = select(RssItem).where(RssItem.feed_id == feed_id, RssItem.id == int(before))
        if channels is not None:
            scope = scope.where(RssItem.src_channel_id.in_([int(channel) for channel in channels]))
        anchor = await session.scalar(scope)
        if anchor is None:
            scope = select(RssItem).where(RssItem.feed_id == feed_id, RssItem.src_msg_id == int(before))
            if channels is not None:
                scope = scope.where(RssItem.src_channel_id.in_([int(channel) for channel in channels]))
            anchor = await session.scalar(
                scope.order_by(RssItem.published_at.desc(), RssItem.id.desc()).limit(1)
            )
        if anchor is None:
            stmt = stmt.where(RssItem.id < int(before))
        else:
            stmt = stmt.where(
                (RssItem.published_at < anchor.published_at)
                | ((RssItem.published_at == anchor.published_at) & (RssItem.id < anchor.id))
            )
    if order == "asc":
        stmt = stmt.order_by(RssItem.published_at.asc(), RssItem.id.asc())
    else:
        stmt = stmt.order_by(RssItem.published_at.desc(), RssItem.id.desc())
    if limit:
        stmt = stmt.limit(int(limit))
    return list((await session.scalars(stmt)).all())


async def own_channel_ids(session, feed_id: int) -> list[int]:
    """The channel ids the subscription follows right now."""
    return [source.channel_id for source in await channels_of(session, feed_id)]


async def count_items(session, feed_id: int, *, channels: Sequence[int] | None = None) -> int:
    """How many items the feed holds, optionally only those of the given channels.

    The channel filter is what keeps a subscription honest after a channel is removed:
    its old posts stay in the store (their links must keep working) but they are no
    longer the feed's own history, so they must not count as "the window is full".
    """
    stmt = select(func.count()).select_from(RssItem).where(RssItem.feed_id == feed_id)
    if channels is not None:
        stmt = stmt.where(RssItem.src_channel_id.in_([int(channel) for channel in channels]))
    return int(await session.scalar(stmt) or 0)


async def drop_feed(session, feed_id: int) -> dict[str, int]:
    """Delete a subscription with everything it owns.

    The cascade on rss_items is a safety net, not the mechanism: a connection with
    foreign keys off (or a row written before the constraint existed) would leave
    orphans behind, and SQLite reuses the highest id, so the next subscription would
    inherit them. Deleting explicitly makes that impossible.
    """
    items = await session.execute(delete(RssItem).where(RssItem.feed_id == feed_id))
    media = await session.execute(delete(RssMedia).where(RssMedia.feed_id == feed_id))
    feed = await session.get(RssFeed, feed_id)
    if feed is not None:
        await session.delete(feed)
    return {"items": int(items.rowcount or 0), "media": int(media.rowcount or 0)}

