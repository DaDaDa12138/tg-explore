"""Shared pieces of the RSS surface: cache headers, tokens, objects, capture.

The public feed and the admin CRUD live in sibling modules; everything both
sides need (object serving, ETag handling, the content-addressed store, the
background-seed state) is here.
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone
from email.utils import format_datetime, parsedate_to_datetime
from typing import Any
from urllib.parse import quote

from fastapi import HTTPException, Request, Response, status
from fastapi.responses import FileResponse
from sqlalchemy import select, update
from telethon import errors

from app.config import Settings
from app.db.models import RssFeed, RssItem, RssMedia
from app.db.session import Database
from app.obs import traffic
from app.rss import assets, capture
from app.rss import store as rss_store
from app.telegram.runtime import RuntimeManager
from app.utils import now, utc_iso

log = logging.getLogger(__name__)
#: A stored object can never change, so it may be cached for a year. This is the
#: whole point of content addressing: the reader stops asking.
OBJECT_CACHE = "public, max-age=31536000, immutable"
FEED_CACHE = "public, max-age=300"
STREAM_CACHE = "private, max-age=3600"
REDIRECT_CACHE = "public, max-age=3600"

#: fetch_count is a rough popularity counter, not an audit trail: one write a minute
#: is enough to show a feed is being read, and a reader that polls every 30s must
#: not turn into a write storm.
TOUCH_SECONDS = 60.0
_touched: dict[int, float] = {}

#: Bytes pulled before the response head is written. A dead attachment (the channel
#: swapped its photo for a link) fails here, where a clean answer is still possible,
#: instead of half way through a 200 whose Content-Length can no longer be honoured.
PREFETCH_BYTES = 64 * 1024


def base_url(request: Request, settings: Settings) -> str:
    """Absolute prefix for links inside the feed.

    Behind Caddy the ASGI server sees 127.0.0.1:8000, and uvicorn only trusts
    forwarded headers from loopback, so the deployment sets PUBLIC_BASE_URL. The
    request headers are the fallback for a direct (LAN) deployment.
    """
    configured = (getattr(settings, "public_base_url", "") or "").strip().rstrip("/")
    if configured:
        return configured
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or request.url.netloc
    return f"{proto}://{host}"


def _iso(value: Any) -> str | None:
    """Feed timestamps are naive UTC in the database; emit them with an explicit Z."""
    return utc_iso(value)


def _http_date(value: datetime | None) -> str:
    stamp = value or now()
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=timezone.utc)
    return format_datetime(stamp.astimezone(timezone.utc), usegmt=True)


def _disposition(name: str) -> str:
    """An attachment name that survives the wire.

    HTTP headers are latin-1, so a Chinese or emoji file name cannot be written
    into one: doing it raised UnicodeEncodeError deep inside the response and
    turned a working video into a 500. RFC 5987 puts the real name in
    filename*=UTF-8''... and keeps a plain ASCII fallback for old readers.
    """
    clean = (name or "attachment").replace('"', "").replace("\\", "").strip()
    plain = clean.encode("ascii", "ignore").decode().strip() or "attachment"
    if plain.startswith("."):
        # "🎬.mp4" keeps only its extension: a name that starts with a dot is a
        # hidden file on every platform, so give it something to be called.
        plain = f"file{plain}"
    if plain == clean:
        return f'inline; filename="{plain}"'
    return f"inline; filename=\"{plain}\"; filename*=UTF-8''{quote(clean)}"


def _serialise(
    feed: RssFeed,
    *,
    base: str,
    items: int,
    limit: int,
    storage: dict | None = None,
    settings: Settings | None = None,
    channel_count: int | None = None,
) -> dict:
    return {
        "id": feed.id,
        "route_id": feed.route_id,
        "account_id": feed.account_id,
        # The list view needs the size, the detail view replaces it with the channels.
        "channel_count": channel_count,
        "block_ads": bool(feed.block_ads),
        "enabled": bool(feed.enabled),
        "token": feed.token,
        "url": rss_store.feed_url(base, feed.token),
        "title": feed.title,
        "description": feed.description,
        "language": feed.language,
        "max_items": feed.max_items,
        "include_media": bool(feed.include_media),
        "media_max_bytes": feed.media_max_bytes,
        # The server refuses anything above this, so the UI has to show the ceiling
        # instead of letting people set a number that quietly does nothing.
        "media_max_bytes_limit": limit,
        "items": items,
        "fetch_count": feed.fetch_count,
        "last_fetched_at": _iso(feed.last_fetched_at),
        "seeded_at": _iso(feed.seeded_at),
        # A background seed may be walking history right now; the panel polls until
        # it lands instead of making the tab wait on Telegram.
        "seeding": feed.id in _SEEDING,
        "storage": storage,
        # The panel has to state the retention it actually gets, not a number copied
        # into the front end that drifts the moment the operator edits .env.
        "retention_days": int(settings.rss_item_retention_days) if settings is not None else None,
        "original_days": (
            int(settings.rss_original_days) if settings is not None and settings.rss_keep_originals else 0
        ),
        "created_at": _iso(feed.created_at),
    }


async def _storage(db: Database) -> dict:
    async with db.read() as session:
        return await assets.usage(session)


async def _feed_by_token(db: Database, token: str) -> RssFeed:
    async with db.read() as session:
        feed = await session.scalar(select(RssFeed).where(RssFeed.token == token))
    if feed is None or not feed.enabled:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "feed not found")
    return feed


async def _touch(db: Database, feed_id: int) -> None:
    stamp = time.monotonic()
    if stamp - _touched.get(feed_id, 0.0) < TOUCH_SECONDS:
        return
    _touched[feed_id] = stamp
    try:
        async with db.write() as session:
            await session.execute(
                update(RssFeed)
                .where(RssFeed.id == feed_id)
                .values(fetch_count=RssFeed.fetch_count + 1, last_fetched_at=now())
            )
    except Exception as exc:  # a counter must not fail a poll
        log.debug("could not record a feed fetch: %s", exc)


def _runtime(runtimes: RuntimeManager, account_id: int):
    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None or runtime.sender is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    return runtime


# --- conditional requests --------------------------------------------------


def _etag_hit(header: str, tag: str) -> bool:
    for raw in (header or "").split(","):
        candidate = raw.strip()
        if candidate == "*":
            return True
        if candidate == tag or candidate.removeprefix("W/") == tag:
            return True
    return False


def _not_modified(request: Request, tag: str, modified: datetime | None) -> bool:
    """True when the reader already holds this exact object.

    If-None-Match wins when both headers are present (RFC 9110), because an ETag is
    exact and a date only has one-second resolution.
    """
    if request.headers.get("if-none-match") is not None:
        return _etag_hit(request.headers.get("if-none-match") or "", tag)
    stamp = request.headers.get("if-modified-since")
    if not stamp or modified is None:
        return False
    try:
        when = parsedate_to_datetime(stamp)
    except (TypeError, ValueError):
        return False
    if when is None:
        return False
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    if modified.tzinfo is None:
        modified = modified.replace(tzinfo=timezone.utc)
    # An HTTP date has one-second resolution: a row created at 12:16:00.123 is still
    # "the same second" the reader was told about, and must answer 304, not 200.
    return modified.replace(microsecond=0) <= when


# --- object serving --------------------------------------------------------


async def _serve_object(request: Request, row: RssMedia, settings: Settings) -> Response | None:
    """Serve a stored object, or None when the file behind the row is gone."""
    path = assets.path_of(settings, row)
    if not path.exists():
        log.warning("rss object %s is missing from the store", row.sha1)
        return None
    tag = f'"{row.sha1}-{row.variant}"'
    headers = {
        "Cache-Control": OBJECT_CACHE,
        "ETag": tag,
        "Last-Modified": _http_date(row.created_at),
        "X-Content-Type-Options": "nosniff",
    }
    if _not_modified(request, tag, row.created_at):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    if row.variant == assets.ORIG and request.query_params.get("download"):
        # A reader that asks for the file gets a file name instead of a browser tab.
        name = f"{row.src_msg_id}-{row.idx}.{row.ext}"
        return FileResponse(path, media_type=row.mime, headers=headers, filename=name)
    return FileResponse(path, media_type=row.mime, headers=headers)


async def _slot(db: Database, feed: RssFeed, item_id: int, index: int, variant: str) -> RssMedia | None:
    async with db.read() as session:
        return await assets.slot(session, feed.id, item_id, index, variant)


async def _capture(
    db: Database,
    runtimes: RuntimeManager,
    feed: RssFeed,
    item: RssItem,
    index: int,
    entry: dict,
    settings: Settings,
) -> bool:
    """Take the bytes now and keep them; the first reader pays, the rest are free."""
    runtime = _runtime(runtimes, feed.account_id)
    marker = traffic.CURRENT_ROUTE.set(int(feed.route_id or 0))
    try:
        return await capture.capture_attachment(
            db,
            runtime=runtime,
            feed=feed,
            item=item,
            index=index,
            entry=entry,
            settings=settings,
        )
    except errors.FloodError as exc:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, f"Telegram asked to wait {exc.seconds}s"
        ) from exc
    except Exception as exc:  # a capture failure must degrade, not 500
        log.warning("rss media %s/%s could not be captured: %s", item.id, index, exc)
        return False
    finally:
        traffic.CURRENT_ROUTE.reset(marker)


def _connected(runtimes: RuntimeManager, account_id: int) -> bool:
    """True when this account can talk to Telegram right now."""
    runtime = runtimes.get(account_id)
    return runtime is not None and runtime.client is not None and runtime.sender is not None


def _is_image(entry: dict) -> bool:
    return (entry.get("kind") or "") == "photo"


# --- the feed --------------------------------------------------------------

#: Feed ids whose background seed is in flight, so a reader polling every minute
#: does not queue one history walk per poll.
_SEEDING: dict[int, asyncio.Task] = {}
#: Feed ids whose last seed failed, and when it may be tried again. A failed walk (a
#: long FloodWait, a dropped connection) must not be retried on every poll.
_SEED_RETRY: dict[int, float] = {}
SEED_RETRY_SECONDS = 300.0
