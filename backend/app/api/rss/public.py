"""The public feed surface: token-addressed XML, media, thumbnails, health."""
from __future__ import annotations

import asyncio
import base64
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response, status
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from sqlalchemy import func, select
from telethon import errors

from app.api.deps import get_app_config, get_db, get_runtimes
from app.config import Settings
from app.db.models import RssFeed, RssItem, RssMedia
from app.db.session import Database
from app.obs import traffic
from app.rss import assets, render
from app.rss import media as rss_media
from app.rss import store as rss_store
from app.telegram.runtime import RuntimeManager

log = logging.getLogger(__name__)
from app.api.rss.common import (
    FEED_CACHE,
    PREFETCH_BYTES,
    REDIRECT_CACHE,
    STREAM_CACHE,
    _capture,
    _connected,
    _disposition,
    _feed_by_token,
    _http_date,
    _is_image,
    _iso,
    _not_modified,
    _runtime,
    _serve_object,
    _slot,
    _touch,
    base_url,
)
from app.api.rss.seeding import _schedule_seed, _window

router = APIRouter(tags=["rss"])


def read_route(path: str):
    """Register GET in the OpenAPI schema, plus a HEAD twin that stays invisible.

    FastAPI derives one operationId per *route*, so methods=["GET", "HEAD"] on a
    single route emits that id twice and app.openapi() warns "Duplicate Operation
    ID" — which breaks any client generated from the document. HEAD only exists
    because readers probe media URLs with it, so it is its own route, out of the
    schema.
    """

    def register(endpoint):
        router.add_api_route(path, endpoint, methods=["GET"])
        router.add_api_route(path, endpoint, methods=["HEAD"], include_in_schema=False)
        return endpoint

    return register


@read_route("/rss/{token}.xml")
async def feed_xml(
    token: str,
    request: Request,
    limit: int | None = Query(default=None, ge=1, le=5000),
    before: int | None = Query(default=None, ge=1),
    since: int | None = Query(default=None, ge=0),
    order: str = Query(default="desc", pattern="^(desc|asc)$"),
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    settings: Settings = Depends(get_app_config),
):
    """The feed itself.

    limit/before/since let a reader that was offline for a day catch up instead of
    losing whatever fell out of the window. Conditional requests are answered from
    the ETag or the Last-Modified date, so a poll every minute costs one row read.
    """
    if not getattr(settings, "rss_enabled", True):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "feeds are disabled")
    feed = await _feed_by_token(db, token)
    size = _window(feed, settings, limit)
    since_at = datetime.fromtimestamp(int(since), tz=timezone.utc).replace(tzinfo=None) if since else None
    async with db.read() as session:
        channels = await rss_store.own_channel_ids(session, feed.id)
        items = await rss_store.items(
            session, feed.id, limit=size, before=before, since=since_at, order=order, channels=channels
        )
        objects = await _objects(session, items)
    if feed.seeded_at is None:
        # A reader that subscribes before the rule ever posted would see an empty
        # document and give up; fill the window from history on the first poll. It is
        # the first poll, not an empty feed, that decides: a feed with three live items
        # still owes its reader the fifty posts that came before them.
        _schedule_seed(db, runtimes, feed, settings)
    tag = render.etag(feed, items)
    modified = render.last_modified(items)
    headers = {"ETag": tag, "Cache-Control": FEED_CACHE}
    if modified is not None:
        headers["Last-Modified"] = _http_date(modified)
    if _not_modified(request, tag, modified):
        await _touch(db, feed.id)
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)
    body = render.build_feed(feed, items, base=base_url(request, settings), objects=objects)
    await _touch(db, feed.id)
    headers["Content-Type"] = "application/rss+xml; charset=utf-8"
    if request.method == "HEAD":
        # FastAPI does not add HEAD by itself; answering it here is what lets a
        # reader check a feed without downloading it.
        return Response(content=b"", headers={**headers, "Content-Length": str(len(body))})
    return Response(body, headers=headers)


async def _objects(session, items: list[RssItem]) -> dict[tuple[int, int], dict[str, tuple[str, str]]]:
    """Which slots already have a stored file, so links can be content-addressed."""
    if not items:
        return {}
    ids = [item.id for item in items]
    rows = list(
        (
            await session.scalars(
                select(RssMedia).where(
                    RssMedia.item_id.in_(ids), RssMedia.variant.in_((assets.THUMB, assets.ORIG))
                )
            )
        ).all()
    )
    known: dict[tuple[int, int], dict[str, tuple[str, str]]] = {}
    for row in rows:
        known.setdefault((row.item_id, row.idx), {})[row.variant] = (row.sha1, row.ext)
    return known


# --- media -----------------------------------------------------------------


def _cap(feed: RssFeed, settings: Settings) -> int:
    """The feed's own ceiling, which can only narrow the server-wide one."""
    return min(int(feed.media_max_bytes or 0) or settings.rss_media_max_bytes, settings.rss_media_max_bytes)


# A one pixel transparent PNG. A reader keeps media URLs in its cache long after an
# entry lost its attachment (a link preview that used to be recorded as a photo, or a
# message Telegram has since dropped), and an <img> that answers 404 stays a broken
# picture for ever. A blank pixel is cheaper than explaining it to every reader, and
# the short max-age means a real preview that appears later is picked up within the
# hour instead of being cached as blank for a year.
BLANK_PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNkYPhfDwAChwGA60e6kgAAAABJRU5ErkJggg=="
)
PLACEHOLDER_CACHE = "public, max-age=3600"


def _placeholder(request: Request) -> Response:
    headers = {"Cache-Control": PLACEHOLDER_CACHE}
    if request.method == "HEAD":
        return Response(
            content=b"",
            media_type="image/png",
            headers={**headers, "Content-Length": str(len(BLANK_PNG))},
        )
    return Response(content=BLANK_PNG, media_type="image/png", headers=headers)


async def _thumb_target(
    db: Database, token: str, item_id: int, index: int, settings: Settings
) -> tuple | None:
    """Resolve a thumbnail slot, or None when there is nothing behind it.

    Unlike _media_target this does not raise for a missing item: the caller answers
    with a blank pixel, because the address may still be sitting in a reader's cache.
    A wrong token stays a 404 - that is a revocation, not a lost picture.
    """
    if not getattr(settings, "rss_enabled", True):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "feeds are disabled")
    feed = await _feed_by_token(db, token)
    if not feed.include_media:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "media is disabled for this feed")
    async with db.read() as session:
        item = await session.get(RssItem, item_id)
        if item is None or item.feed_id != feed.id:
            return None
        entries = item.media_json or []
    if index < 0 or index >= len(entries):
        return None
    return feed, item, entries[index], index


async def _media_target(db: Database, token: str, item_id: int, index: int, settings: Settings) -> tuple:
    if not getattr(settings, "rss_enabled", True):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "feeds are disabled")
    feed = await _feed_by_token(db, token)
    if not feed.include_media:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "media is disabled for this feed")
    async with db.read() as session:
        item = await session.get(RssItem, item_id)
        if item is None or item.feed_id != feed.id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "item not found")
    entries = item.media_json or []
    if index < 0 or index >= len(entries):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such attachment")
    entry = entries[index]
    cap = _cap(feed, settings)
    size = int(entry.get("size") or 0)
    if size <= 0:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "attachment has no size")
    if size > cap:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "attachment is larger than the feed allows")
    return feed, item, entry, index, size


@read_route("/rss/{token}/media/{item_id}/{index}")
async def media(
    token: str,
    item_id: int,
    index: int,
    request: Request,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    settings: Settings = Depends(get_app_config),
):
    """The original attachment.

    A stored original is served from disk and never changes. A picture whose original
    is gone (past rss_original_days) redirects to the small copy that is kept for
    good; a video, which is never stored, is streamed through the account's own gate,
    pacer and throttle window and counted as traffic of the feed's rule.
    """
    feed, item, entry, index, _size = await _media_target(db, token, item_id, index, settings)
    base = base_url(request, settings)

    row = await _slot(db, feed, item.id, index, assets.ORIG)
    if row is not None:
        served = await _serve_object(request, row, settings)
        if served is not None:
            return served

    if _is_image(entry):
        # Only ask Telegram when the account is actually reachable: an offline account
        # must still get the redirect to the small copy instead of a 409.
        if _connected(runtimes, feed.account_id) and await _capture(
            db, runtimes, feed, item, index, entry, settings
        ):
            row = await _slot(db, feed, item.id, index, assets.ORIG)
            if row is not None:
                served = await _serve_object(request, row, settings)
                if served is not None:
                    return served
        small = await _slot(db, feed, item.id, index, assets.THUMB)
        if small is not None and assets.path_of(settings, small).exists():
            return RedirectResponse(
                render.slot_url(base, feed.token, item.id, index, "thumb"),
                status_code=status.HTTP_301_MOVED_PERMANENTLY,
                headers={"Cache-Control": REDIRECT_CACHE},
            )
        # A picture is stored before it is announced, so there is no length to guess:
        # streaming one would mean declaring a Content-Length the read may not reach,
        # and a body that stops half way resets the reader's connection.
        if not _connected(runtimes, feed.account_id):
            raise HTTPException(status.HTTP_503_SERVICE_UNAVAILABLE, "the account is not connected")
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, "the picture could not be read from Telegram right now"
        )
    return await _stream(request, db, runtimes, settings, feed, item, entry, index)


@read_route("/rss/{token}/thumb/{item_id}/{index}")
async def media_thumb(
    token: str,
    item_id: int,
    index: int,
    request: Request,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    settings: Settings = Depends(get_app_config),
):
    """The small copy - the one address that outlives the message.

    It is created on first use and then never deleted, so an entry that scrolled out
    of the window months ago still shows its picture.
    """
    target = await _thumb_target(db, token, item_id, index, settings)
    if target is None:
        return _placeholder(request)
    feed, item, entry, index = target
    row = await _slot(db, feed, item.id, index, assets.THUMB)
    if row is None:
        await _capture(db, runtimes, feed, item, index, entry, settings)
        row = await _slot(db, feed, item.id, index, assets.THUMB)
    if row is None:
        # Nothing behind this slot: a reader's cached URL, a preview that never was a
        # file, or a message Telegram has dropped. Answer with a blank pixel.
        return _placeholder(request)
    served = await _serve_object(request, row, settings)
    if served is None:
        raise HTTPException(status.HTTP_410_GONE, "the preview was removed from the store")
    return served


@read_route("/rss/{token}/f/{name}")
async def media_object(
    token: str,
    name: str,
    request: Request,
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_config),
):
    """The canonical, content-addressed address of one stored file."""
    if not getattr(settings, "rss_enabled", True):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "feeds are disabled")
    feed = await _feed_by_token(db, token)
    digest, _, _ext = name.partition(".")
    digest = digest.lower()
    if len(digest) != 40 or any(char not in "0123456789abcdef" for char in digest):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such object")
    async with db.read() as session:
        row = await assets.by_sha(session, feed.id, digest)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "no such object")
    served = await _serve_object(request, row, settings)
    if served is None:
        raise HTTPException(status.HTTP_410_GONE, "the object was removed from the store")
    return served


@read_route("/rss/{token}/health")
async def feed_health(token: str, db: Database = Depends(get_db), settings: Settings = Depends(get_app_config)):
    """What a reader (or a monitoring job) needs to know about this feed's store."""
    feed = await _feed_by_token(db, token)
    async with db.read() as session:
        channels = await rss_store.own_channel_ids(session, feed.id)
        items = await rss_store.count_items(session, feed.id, channels=channels)
        last_item = await session.scalar(
            select(func.max(RssItem.published_at)).where(
                RssItem.feed_id == feed.id, RssItem.src_channel_id.in_(channels)
            )
        )
        oldest = await session.scalar(select(func.min(RssMedia.created_at)).where(RssMedia.feed_id == feed.id))
        usage = await assets.usage(session)
    payload = {
        "feed": feed.id,
        "enabled": bool(feed.enabled),
        "items": items,
        "last_item_at": _iso(last_item),
        "last_fetched_at": _iso(feed.last_fetched_at),
        "seeded_at": _iso(feed.seeded_at),
        "oldest_media_at": _iso(oldest),
        "media": usage,
        "retention_days": int(settings.rss_item_retention_days),
        "original_days": int(settings.rss_original_days) if settings.rss_keep_originals else 0,
    }
    return JSONResponse(payload, headers={"Cache-Control": "no-store"})


async def _stream(
    request: Request,
    db: Database,
    runtimes: RuntimeManager,
    settings: Settings,
    feed: RssFeed,
    item: RssItem,
    entry: dict,
    index: int,
) -> Response:
    """Stream one attachment straight from Telegram, honouring Range."""
    runtime = _runtime(runtimes, feed.account_id)
    msg_id = int(entry.get("msg") or item.src_msg_id)
    try:
        message = await rss_media.resolve(runtime, item.src_channel_id, msg_id)
    except errors.FloodError as exc:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, f"Telegram asked to wait {exc.seconds}s") from exc
    if message is None:
        raise HTTPException(status.HTTP_410_GONE, "the source message is gone")

    # The item remembers the size the post had when it was recorded; the message is
    # what exists now. Trust the message: a channel that replaced its photo with a link
    # leaves an item with nothing to serve, and 410 is the honest answer - the 200 that
    # used to follow died half way and reset the reader's stream.
    live = rss_media.payload_size(message)
    if live <= 0:
        raise HTTPException(status.HTTP_410_GONE, "the attachment is no longer available")
    if live > _cap(feed, settings):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "attachment is larger than the feed allows")
    size = live

    tag = f'"{item.id}-{index}-{size}"'
    headers = {"ETag": tag, "Cache-Control": STREAM_CACHE}
    if _not_modified(request, tag, None):
        return Response(status_code=status.HTTP_304_NOT_MODIFIED, headers=headers)

    try:
        window = rss_media.parse_range(request.headers.get("range"), size)
    except rss_media.RangeNotSatisfiable:
        return Response(
            status_code=status.HTTP_416_REQUESTED_RANGE_NOT_SATISFIABLE,
            headers={"Content-Range": f"bytes */{size}", "Accept-Ranges": "bytes"},
        )
    start, end = window if window is not None else (0, size - 1)
    name = str(entry.get("name") or f"{item.src_msg_id}-{index}")
    headers.update(
        {
            "Accept-Ranges": "bytes",
            "Content-Length": str(end - start + 1),
            "Content-Type": str(entry.get("mime") or "application/octet-stream"),
            "Content-Disposition": _disposition(name),
        }
    )
    if window is not None:
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"

    sender = runtime.sender
    route_id = int(feed.route_id or 0)
    length = end - start + 1
    # First chunk before the head: if Telegram cannot produce a single byte, the client
    # still gets a status code it can act on.
    marker = traffic.CURRENT_ROUTE.set(route_id)
    try:
        async with rss_media.gate_for(runtime):
            first = await rss_media.read_prefix(sender, message, start, min(length, PREFETCH_BYTES))
    except errors.FloodError as exc:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, f"Telegram asked to wait {exc.seconds}s") from exc
    except Exception as exc:
        log.warning("rss media %s/%s could not start: %s", item.id, index, exc)
        raise HTTPException(
            status.HTTP_502_BAD_GATEWAY, "the attachment could not be read from Telegram"
        ) from exc
    finally:
        traffic.CURRENT_ROUTE.reset(marker)
    first = first[:length]
    if not first:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, "Telegram returned no data for this attachment")

    async def body():
        marker = traffic.CURRENT_ROUTE.set(route_id)
        produced = len(first)
        try:
            yield first
            offset = start + len(first)
            if offset <= end:
                async with rss_media.gate_for(runtime):
                    async for chunk in rss_media.stream(sender, message, offset, end):
                        produced += len(chunk)
                        yield chunk
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # a reader hanging up is normal; log the rest
            log.warning("rss media %s/%s failed after %s of %s bytes: %s", item.id, index, produced, length, exc)
            raise
        finally:
            traffic.CURRENT_ROUTE.reset(marker)
        if produced < length:
            # The head is already out, so the only honest thing left is to say why the
            # body stopped; a silent short body is what uvicorn reports as a protocol error.
            log.warning(
                "rss media %s/%s ended after %s of %s bytes; Telegram has less than it announced",
                item.id,
                index,
                produced,
                length,
            )

    if request.method == "HEAD":
        return Response(status_code=status.HTTP_200_OK, headers=headers)

    return StreamingResponse(
        body(), status_code=status.HTTP_206_PARTIAL_CONTENT if window else status.HTTP_200_OK, headers=headers
    )


# --- admin -----------------------------------------------------------------



@read_route("/rss/favicon.ico")
async def rss_favicon():
    """Readers ask for a favicon beside every feed address; answer quietly."""
    return Response(status_code=status.HTTP_204_NO_CONTENT)


@read_route("/rss/{rest:path}")
async def rss_not_found(rest: str):
    """Nothing under /rss/ may fall through to the SPA.

    A missing segment used to answer 200 with the app HTML, which a reader (and a
    browser img tag) sees as a broken image instead of a clean "gone".
    """
    raise HTTPException(status.HTTP_404_NOT_FOUND, "not an rss address")
