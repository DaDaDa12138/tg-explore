"""Admin CRUD for feeds: preview, list, create, update, rotate, delete, seed."""
from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from telethon import errors

from app.api.deps import current_user, get_app_config, get_db, get_runtimes
from app.config import Settings
from app.db.models import RssFeed, RssFeedSource, Source
from app.db.session import Database
from app.rss import render
from app.rss import repair as rss_repair
from app.rss import seed as rss_seed
from app.rss import store as rss_store
from app.telegram.runtime import RuntimeManager

log = logging.getLogger(__name__)
from app.api.rss.common import (
    _SEED_RETRY,
    _SEEDING,
    _runtime,
    _serialise,
    _storage,
    base_url,
)
from app.api.rss.seeding import _release_seed, _schedule_seed, _warm_feed
from app.api.schemas import (
    RssChannelListOut,
    RssDeleteOut,
    RssFeedDetailOut,
    RssFeedListOut,
    RssPreviewOut,
    RssRepairOut,
    RssSeedOut,
)
from app.utils import utc_iso

admin = APIRouter(prefix="/api/rss", tags=["rss"])

class FeedUpdate(BaseModel):
    enabled: bool | None = None
    title: str | None = Field(default=None, max_length=255)
    description: str | None = Field(default=None, max_length=1024)
    language: str | None = Field(default=None, max_length=16)
    max_items: int | None = Field(default=None, ge=1, le=1000)
    include_media: bool | None = None
    media_max_bytes: int | None = Field(default=None, ge=0)
    block_ads: bool | None = None
    #: When present it replaces the whole set; omitted means "keep following these".
    source_ids: list[int] | None = None


class FeedCreate(BaseModel):
    account_id: int
    source_ids: list[int] = Field(min_length=1, max_length=500)
    title: str | None = Field(default=None, max_length=255)
    description: str | None = Field(default=None, max_length=1024)
    language: str = Field(default="zh-CN", max_length=16)
    max_items: int | None = Field(default=None, ge=1, le=1000)


class SeedIn(BaseModel):
    limit: int | None = Field(default=None, ge=1, le=1000)


async def _feed_or_404(db: Database, feed_id: int) -> RssFeed:
    async with db.read() as session:
        feed = await session.get(RssFeed, feed_id)
    if feed is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "feed not found")
    return feed


async def _checked_sources(session, account_id: int, source_ids: list[int]) -> list[Source]:
    """The channels this account really owns, or a 400 naming the mismatch.

    Accepting a foreign source id would publish another account's channels, so the
    set is verified against the account instead of trusted.
    """
    wanted = sorted({int(source_id) for source_id in source_ids})
    if not wanted:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "choose at least one channel")
    rows = list(
        (
            await session.scalars(
                select(Source).where(Source.account_id == int(account_id), Source.id.in_(wanted))
            )
        ).all()
    )
    found = {row.id for row in rows}
    missing = [source_id for source_id in wanted if source_id not in found]
    if missing:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"unknown channel(s) for this account: {missing}")
    return rows


async def _detail(db: Database, feed: RssFeed, request: Request, settings: Settings) -> dict:
    async with db.read() as session:
        channels = await rss_store.channels_of(session, feed.id)
        items = await rss_store.count_items(session, feed.id, channels=[row.channel_id for row in channels])
    body = _serialise(
        feed,
        base=base_url(request, settings),
        items=items,
        limit=settings.rss_media_max_bytes,
        storage=await _storage(db),
        settings=settings,
        channel_count=len(channels),
    )
    body["channels"] = [
        {
            "id": row.id,
            "channel_id": row.channel_id,
            "title": row.title,
            "username": row.username,
            "enabled": bool(row.enabled),
            "unreadable": bool(row.unreadable),
        }
        for row in channels
    ]
    return body


@admin.get("/feeds/{feed_id}/preview", response_model=RssPreviewOut)
async def preview_feed(
    feed_id: int,
    limit: int = Query(default=10, ge=1, le=50),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """The newest entries, as a reader will see them.

    Verifying a subscription used to mean pasting the address into a reader and
    wondering whether a blank page was the reader's fault. This answers the same
    question inside the app: the same window (the channels the feed follows now,
    newest first), the same title rule and the same media summary as the document.
    """
    feed = await _feed_or_404(db, feed_id)
    async with db.read() as session:
        channels = await rss_store.channels_of(session, feed.id)
        rows = await rss_store.items(
            session,
            feed.id,
            limit=limit,
            channels=[row.channel_id for row in channels],
        )
    items = []
    for row in rows:
        media = row.media_json or []
        items.append(
            {
                "id": row.id,
                "title": row.title or "(无标题)",
                "published_at": utc_iso(row.published_at),
                "channel": row.channel_title,
                "kinds": [str(entry.get("kind") or "document") for entry in media],
                "summary": render.summary(row.text) or render.media_summary(media),
                "link": row.link,
            }
        )
    return {"feed_id": feed.id, "items": items, "shown": len(items)}


@admin.get("/feeds", response_model=RssFeedListOut)
async def list_feeds(
    request: Request,
    account_id: int | None = Query(default=None),
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    """Every subscription, with the channels it covers.

    One page for the whole feature: a subscription is about channels the account
    follows, not about a forwarding rule, so this list is the feature's home.
    """
    async with db.read() as session:
        stmt = select(RssFeed).order_by(RssFeed.id.desc())
        if account_id is not None:
            stmt = stmt.where(RssFeed.account_id == int(account_id))
        feeds = list((await session.scalars(stmt)).all())
        counts = await rss_store.channel_counts(session, [feed.id for feed in feeds])
        sizes = {
            feed.id: await rss_store.count_items(
                session, feed.id, channels=await rss_store.own_channel_ids(session, feed.id)
            )
            for feed in feeds
        }
    storage = await _storage(db)
    base = base_url(request, settings)
    return {
        "feeds": [
            _serialise(
                feed,
                base=base,
                items=sizes.get(feed.id, 0),
                limit=settings.rss_media_max_bytes,
                storage=storage,
                settings=settings,
                channel_count=counts.get(feed.id, 0),
            )
            for feed in feeds
        ]
    }


@admin.post("/feeds", status_code=status.HTTP_201_CREATED, response_model=RssFeedDetailOut)
async def create_feed(
    payload: FeedCreate,
    request: Request,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    """Turn a set of followed channels into one subscription address."""
    async with db.write() as session:
        channels = await _checked_sources(session, payload.account_id, payload.source_ids)
        feed = await rss_store.create_feed(
            session,
            url=db.url,
            account_id=payload.account_id,
            source_ids=[row.id for row in channels],
            title=payload.title or rss_store.default_title(channels),
            description=payload.description or "",
            language=payload.language,
            max_items=max(1, min(int(payload.max_items or settings.rss_default_max_items), settings.rss_feed_limit_max)),
        )
        feed_id = feed.id
    # A channel a subscription follows is polled every round, so the history budget
    # is spent where a reader is actually waiting.
    runtime = runtimes.get(feed.account_id)
    if runtime is not None:
        await runtime.reload_sources()
    # A brand new address that answers with an empty document looks broken, so the
    # first window is filled from the channels' own history straight away.
    _schedule_seed(db, runtimes, feed, settings)
    stored = await _feed_or_404(db, feed_id)
    return await _detail(db, stored, request, settings)


@admin.get("/feeds/{feed_id}", response_model=RssFeedDetailOut)
async def get_feed(
    feed_id: int,
    request: Request,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    feed = await _feed_or_404(db, feed_id)
    if feed.seeded_at is None:
        _schedule_seed(db, runtimes, feed, settings)
    return await _detail(db, feed, request, settings)


@admin.patch("/feeds/{feed_id}", response_model=RssFeedDetailOut)
async def update_feed(
    feed_id: int,
    payload: FeedUpdate,
    request: Request,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    fields = payload.model_fields_set - {"source_ids"}
    async with db.write() as session:
        feed = await session.get(RssFeed, feed_id)
        if feed is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "feed not found")
        for field in fields:
            value = getattr(payload, field)
            if value is None:
                continue
            setattr(feed, field, value)
        if payload.max_items is not None:
            # max_items is a window, not a delete order: items live on until
            # rss_item_retention_days, so a reader never loses a link it already has.
            feed.max_items = max(1, min(int(payload.max_items), int(settings.rss_feed_limit_max)))
        if payload.source_ids is not None:
            channels = await _checked_sources(session, feed.account_id, payload.source_ids)
            await rss_store.set_channels(session, feed, [row.id for row in channels])
    stored = await _feed_or_404(db, feed_id)
    if payload.source_ids is not None:
        runtime = runtimes.get(stored.account_id)
        if runtime is not None:
            await runtime.reload_sources()
        if stored.seeded_at is None:
            _schedule_seed(db, runtimes, stored, settings)
    return await _detail(db, stored, request, settings)


@admin.post("/feeds/{feed_id}/rotate", response_model=RssFeedDetailOut)
async def rotate_token(
    feed_id: int,
    request: Request,
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    """Revoke the old address by replacing the token."""
    async with db.write() as session:
        feed = await session.get(RssFeed, feed_id)
        if feed is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "feed not found")
        feed.token = rss_store.new_token()
    log.info("rss feed %s: token rotated", feed_id)
    stored = await _feed_or_404(db, feed_id)
    return await _detail(db, stored, request, settings)


@admin.delete("/feeds/{feed_id}", response_model=RssDeleteOut)
async def delete_feed(feed_id: int, db: Database = Depends(get_db), _user=Depends(current_user)):
    """Drop a subscription together with its items and stored media.

    The rows have to go explicitly. SQLite reuses the highest id, so an orphaned item
    would be handed to the next subscription created after this one — which is exactly
    how a brand new feed once showed another channel's posts.
    """
    async with db.write() as session:
        feed = await session.get(RssFeed, feed_id)
        if feed is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "feed not found")
        removed = await rss_store.drop_feed(session, feed_id)
    _SEEDING.pop(feed_id, None)
    _SEED_RETRY.pop(feed_id, None)
    log.info("rss feed %s: deleted (%s item(s), %s stored file(s))", feed_id, removed["items"], removed["media"])
    return {"ok": True, **removed}


@admin.post("/feeds/{feed_id}/seed", response_model=RssSeedOut)
async def seed_now(
    feed_id: int,
    payload: SeedIn,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    """Give a feed a past: the recent posts of every channel it follows.

    Idempotent - the item unique index means clicking twice adds nothing.
    """
    feed = await _feed_or_404(db, feed_id)
    runtime = _runtime(runtimes, feed.account_id)
    running = _SEEDING.get(feed.id)
    if running is not None and running is not asyncio.current_task():
        # The panel polls, so a walk may already be in flight; two walks at once are
        # exactly what earns a FloodWait. Wait for it, then fill whatever is missing.
        try:
            await asyncio.wait_for(asyncio.shield(running), timeout=180)
        except Exception:  # the other walk logs its own failure
            pass
    _SEEDING[feed.id] = asyncio.current_task()
    try:
        result = await rss_seed.seed_feed(db, runtime, feed, settings, limit=payload.limit)
        await _warm_feed(db, feed, settings, int(payload.limit or settings.rss_seed_limit))
    except errors.FloodError as exc:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, f"Telegram asked to wait {exc.seconds}s") from exc
    except errors.RPCError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Telegram refused the history read: {exc}") from exc
    finally:
        _release_seed(feed.id)
    async with db.read() as session:
        items = await rss_store.count_items(
            session, feed.id, channels=await rss_store.own_channel_ids(session, feed.id)
        )
    return {"added": result["items"], "channels": result["channels"], "items": items}


@admin.post("/feeds/{feed_id}/repair", response_model=RssRepairOut)
async def repair_feed(
    feed_id: int,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    """Rewrite items whose media list names a file that does not exist.

    Only Telegram can tell a link preview from a photo, so this reads the messages
    behind the items again and drops the ones that never carried a file. Safe to run
    twice: an item that already matches is left alone.
    """
    feed = await _feed_or_404(db, feed_id)
    runtime = _runtime(runtimes, feed.account_id)
    try:
        result = await rss_repair.repair_feed(db, runtime, feed, settings)
    except errors.FloodError as exc:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, f"Telegram asked to wait {exc.seconds}s") from exc
    except errors.RPCError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, f"Telegram refused the read: {exc}") from exc
    return result


@admin.get("/channels", response_model=RssChannelListOut)
async def list_channels(
    account_id: int,
    q: str = Query(default="", max_length=80),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Channels the account follows, for the picker.

    Ordered by title so the list is stable while someone is ticking boxes.
    """
    async with db.read() as session:
        stmt = (
            select(Source)
            .where(Source.account_id == int(account_id))
            .order_by(Source.title)
        )
        rows = list((await session.scalars(stmt)).all())
        taken: dict[int, list[int]] = {}
        links = (
            await session.execute(
                select(RssFeedSource.source_id, RssFeedSource.feed_id)
                .join(RssFeed, RssFeed.id == RssFeedSource.feed_id)
                .where(RssFeed.account_id == int(account_id))
            )
        ).all()
    for source_id, feed_id in links:
        taken.setdefault(int(source_id), []).append(int(feed_id))
    needle = q.strip().lower()
    channels = [
        {
            "id": row.id,
            "channel_id": row.channel_id,
            "title": row.title,
            "username": row.username,
            "enabled": bool(row.enabled),
            "unreadable": bool(row.unreadable),
            "feeds": taken.get(row.id, []),
        }
        for row in rows
        if not needle or needle in (row.title or "").lower() or needle in (row.username or "").lower()
    ]
    return {"channels": channels}


