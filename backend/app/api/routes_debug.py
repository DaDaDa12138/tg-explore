"""Read-only inspection helpers for troubleshooting (admin only)."""
from __future__ import annotations

import functools
import hashlib
import os
import tempfile
import time
import traceback
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from sqlalchemy import select
from telethon import errors, types, utils
from telethon.tl import functions
from telethon.tl.types import PeerChannel

from app.api.deps import current_user, get_db, get_runtimes
from app.config import get_settings
from app.db.models import D_SENT, Delivery, Route
from app.db.session import Database
from app.pipeline import deliver, preview, spam
from app.pipeline.transform import media_kind, post_video_reason, video_skip_reason
from app.telegram import speed
from app.telegram import upload as uploader
from app.telegram.runtime import RuntimeManager
from app.utils import utc_iso

router = APIRouter(prefix="/api/debug", tags=["debug"])


def _telegram_errors(func):
    """Answer Telegram failures with an HTTP error instead of an ASGI traceback.

    A diagnostic endpoint is worth most exactly when the account is in trouble,
    so a flood wait must read as "wait a few seconds", not as a 500 with a stack
    trace in the container log.
    """

    @functools.wraps(func)
    async def wrapper(*args, **kwargs):
        try:
            return await func(*args, **kwargs)
        except HTTPException:
            raise
        except errors.FloodError as exc:
            seconds = int(getattr(exc, "seconds", 0) or 0)
            detail = f"Telegram 正在限流，请 {seconds} 秒后再试" if seconds else "Telegram 正在限流，请稍后再试"
            raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, detail) from exc
        except errors.RPCError as exc:
            raise HTTPException(
                status.HTTP_502_BAD_GATEWAY, f"Telegram 返回错误：{type(exc).__name__}: {exc}"
            ) from exc

    return wrapper


def _entity_detail(message: Any, entity: Any) -> dict:
    raw = (message.message or "").encode("utf-16-le")
    start, end = entity.offset * 2, (entity.offset + entity.length) * 2
    return {
        "type": type(entity).__name__,
        "offset": entity.offset,
        "length": entity.length,
        "url": getattr(entity, "url", None),
        "text": raw[start:end].decode("utf-16-le", "replace"),
    }


def describe(message: Any) -> dict:
    if message is None:
        return {"exists": False}
    media = getattr(message, "media", None)
    info: dict[str, Any] = {
        "exists": True,
        "id": message.id,
        "date": utc_iso(message.date),
        "text": (message.message or "")[:200],
        "grouped_id": getattr(message, "grouped_id", None),
        "media_type": type(media).__name__ if media is not None else None,
        "entities": len(getattr(message, "entities", None) or []),
        # Offsets are UTF-16 units; the slice shows what the entity actually covers.
        "entity_detail": [_entity_detail(message, entity) for entity in (getattr(message, "entities", None) or [])],
        "noforwards": getattr(message, "noforwards", None),
        # A non-null replies counter is the only sign that a post has a comment thread.
        "replies": getattr(getattr(message, "replies", None), "replies", None),
    }
    fwd = getattr(message, "fwd_from", None)
    if fwd is not None:
        # A reposted message has no discussion of its own: the comments sit under the
        # original post, in the channel that fwd_from points at.
        info["fwd_from"] = {
            "type": type(fwd).__name__,
            "channel_id": getattr(getattr(fwd, "from_id", None), "channel_id", None),
            "date": utc_iso(getattr(fwd, "date", None)),
        }
    photo = getattr(media, "photo", None)
    if photo is not None:
        info["photo"] = {
            "type": type(photo).__name__,
            "id": getattr(photo, "id", None),
            "access_hash": getattr(photo, "access_hash", None),
            "file_reference_len": len(getattr(photo, "file_reference", b"") or b""),
            "dc_id": getattr(photo, "dc_id", None),
            "sizes": len(getattr(photo, "sizes", None) or []),
        }
    document = getattr(media, "document", None)
    if document is not None:
        info["document"] = {
            "type": type(document).__name__,
            "id": getattr(document, "id", None),
            "access_hash": getattr(document, "access_hash", None),
            "file_reference_len": len(getattr(document, "file_reference", b"") or b""),
            "mime_type": getattr(document, "mime_type", None),
            "size": getattr(document, "size", None),
            "dc_id": getattr(document, "dc_id", None),
            "attributes": [type(a).__name__ for a in (getattr(document, "attributes", None) or [])],
            # A video without a thumbnail shows up as a blank cover in Telegram.
            "thumbs": [
                {
                    "type": type(t).__name__,
                    "w": getattr(t, "w", None),
                    "h": getattr(t, "h", None),
                    "size": getattr(t, "size", None),
                }
                for t in (getattr(document, "thumbs", None) or [])
            ],
            "video_thumbs": len(getattr(document, "video_thumbs", None) or []),
        }
        for attribute in getattr(document, "attributes", None) or []:
            if isinstance(attribute, types.DocumentAttributeVideo):
                # What the video floor looks at, so "why was this one skipped" can be
                # answered without guessing from the thumbnail size.
                info["video"] = {
                    "width": getattr(attribute, "w", 0),
                    "height": getattr(attribute, "h", 0),
                    "duration": getattr(attribute, "duration", 0),
                    "round": bool(getattr(attribute, "round_message", False)),
                    "streaming": bool(getattr(attribute, "supports_streaming", False)),
                    "animated": any(
                        isinstance(other, types.DocumentAttributeAnimated)
                        for other in getattr(document, "attributes", None) or []
                    ),
                    "size_mb": round((getattr(document, "size", 0) or 0) / 1048576, 1),
                }
    if media is not None and not info.get("photo") and not info.get("document"):
        info["media_raw"] = repr(media)[:300]
    return info


@router.get("/recent")
@_telegram_errors
async def recent_messages(
    account_id: int,
    channel_id: int,
    limit: int = 5,
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """The newest messages of a channel, to see what a rule would pick up."""
    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None or not runtime.client.is_connected():
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    entity = await runtime.client.get_entity(PeerChannel(channel_id))
    messages = []
    async for message in runtime.client.iter_messages(entity, limit=max(1, min(limit, 20))):
        messages.append(describe(message))
    return {"messages": messages}


@router.get("/message")
@_telegram_errors
async def inspect_message(
    account_id: int,
    channel_id: int,
    msg_id: int,
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None or not runtime.client.is_connected():
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    entity = await runtime.client.get_entity(PeerChannel(channel_id))
    message = await runtime.client.get_messages(entity, ids=msg_id)
    return describe(message)


@router.get("/album")
@_telegram_errors
async def inspect_album(
    account_id: int,
    channel_id: int,
    msg_id: int,
    floor: int = 1080,
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """The album a message belongs to, as the video floor sees it.

    The floor is judged per post, so the preview has to read the whole album first.
    When that read fails the entry falls back to a single message and looks
    sendable, which is exactly the case this endpoint makes visible.
    """
    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None or not runtime.client.is_connected():
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    client = runtime.client
    entity = await client.get_entity(PeerChannel(channel_id))
    peer = types.InputPeerChannel(channel_id=channel_id, access_hash=int(getattr(entity, "access_hash", 0) or 0))
    message = await client.get_messages(peer, ids=msg_id)
    if message is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "message not found")
    post, resolved = await preview._post_of(client, peer, message, {})
    filter_json = {"min_video_short_side": max(0, floor)}
    return {
        "grouped_id": getattr(message, "grouped_id", None),
        "resolved": resolved,
        "count": len(post),
        "ids": [item.id for item in post],
        "post": [describe(item) for item in post],
        "video_reasons": [video_skip_reason(item, filter_json) for item in post],
        "post_reason": post_video_reason(post, filter_json),
    }


@router.get("/fetch")
@_telegram_errors
async def fetch_bytes(
    account_id: int,
    channel_id: int,
    msg_id: int,
    offset: int = 0,
    length: int = 512 * 1024,
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Read one byte range the way a delivery does, and say what went wrong.

    GetFile's parameters are what Telegram judges when it answers LIMIT_INVALID,
    so the diagnostic has to show the exact offset/length the sender would use
    and the traceback that came back, not a re-typed request of our own.
    """
    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None or not runtime.client.is_connected():
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    client = runtime.client
    message = await client.get_messages(await client.get_entity(PeerChannel(channel_id)), ids=msg_id)
    if message is None or message.media is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "message has no media")
    size = deliver.Sender._file_size(message)
    offset = max(0, min(int(offset), max(0, size - 1)))
    length = max(1, int(length))
    payload: dict[str, Any] = {
        "msg_id": msg_id,
        "media": type(message.media).__name__,
        "size": size,
        "offset": offset,
        "length": length,
        "request_size": length - length % 4096,
        "tail": size - offset,
    }
    try:
        data = await deliver.fetch_range(client, message, offset, length)
        payload.update({"bytes": len(data), "sha": hashlib.sha256(data).hexdigest()[:16]})
    except Exception as exc:  # the point of the endpoint is the failure
        payload.update(
            {
                "error": f"{type(exc).__name__}: {exc}",
                "traceback": traceback.format_exc().splitlines()[-12:],
            }
        )
    return payload


@router.get("/compare")
@_telegram_errors
async def compare_messages(
    account_id: int,
    src_channel_id: int,
    src_msg_id: int,
    dst_channel_id: int,
    dst_msg_id: int,
    samples: int = 5,
    window: int = 256 * 1024,
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Compare sample windows of a source and a delivered file, byte by byte.

    A re-upload is assembled from parts we sent ourselves, so the only proof that
    the copy is intact is to read the same bytes back from both channels.
    """
    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None or not runtime.client.is_connected():
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    client = runtime.client
    src = await client.get_messages(await client.get_entity(PeerChannel(src_channel_id)), ids=src_msg_id)
    dst = await client.get_messages(await client.get_entity(PeerChannel(dst_channel_id)), ids=dst_msg_id)
    if src is None or dst is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "message not found")
    src_size = int(getattr(getattr(src, "document", None), "size", 0) or 0)
    dst_size = int(getattr(getattr(dst, "document", None), "size", 0) or 0)
    size = min(src_size, dst_size)
    if not size:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "both messages must carry a document")
    window = max(4096, min(window, size))

    async def digest(message: Any, offset: int) -> str:
        chunk = await deliver.fetch_range(client, message, offset, window)
        return hashlib.sha256(chunk).hexdigest() if chunk else ""

    picks = {0, max(0, size - window)}
    picks.update(max(0, min(size - window, size * index // max(1, samples))) for index in range(samples))
    windows = [
        {"offset": offset, "src": await digest(src, offset), "dst": await digest(dst, offset)}
        for offset in sorted(picks)
    ]
    return {
        "src_size": src_size,
        "dst_size": dst_size,
        "size_matches": src_size == dst_size,
        "windows": windows,
        "identical": all(item["src"] == item["dst"] for item in windows),
    }


@router.get("/tasks")
async def inspect_tasks(
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Dump every asyncio task with its deepest stack frames.

    When a delivery seems stuck the queue shows rows in "sending" and nothing in
    the log, so the only way to see where it waits is to look at the coroutines.
    """
    import asyncio
    import traceback

    out = []
    for task in asyncio.all_tasks():
        if task.done():
            continue
        # Task.get_stack() only reports the outermost coroutine, so walk the
        # await chain to find the call that is actually blocking.
        chain: list[str] = []
        coro = task.get_coro()
        while coro is not None:
            name = getattr(coro, "__qualname__", None) or repr(coro)
            frame = getattr(coro, "cr_frame", None)
            if frame is not None:
                where = "".join(traceback.format_stack(frame, limit=1)).strip().splitlines()[-1].strip()
                name = f"{name} @ {where}"
            chain.append(name)
            coro = getattr(coro, "cr_await", None)
        out.append(
            {
                "name": task.get_name(),
                "chain": chain,
            }
        )
    workers = {
        f"{account_id}:{route_id}": {
            "account_id": account_id,
            "route_id": route_id,
            "destination": worker.dst_channel_id,
            "running": worker._task is not None and not worker._task.done(),
        }
        for account_id, runtime in runtimes.runtimes.items()
        for route_id, worker in runtime.workers.items()
    }
    return {"tasks": out, "workers": workers}

@router.get("/catchup")
async def inspect_catchup(
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Show where the compensation loop stands for each account.

    "Is the channel quiet or is the cursor stuck?" is the question this answers:
    `lag` is how many messages behind the channel head the source is, `due`/`hot`/
    `used` say how many channels the next round will actually ask about and why,
    and the pacer rates say how much of the request budget is left to spend.
    """
    out: dict[str, Any] = {}
    for account_id, runtime in runtimes.runtimes.items():
        sources = sorted(runtime.sources.values(), key=lambda item: item.id)
        # Ties break on id so the list is stable when several channels are equally behind.
        behind = sorted(
            sources,
            key=lambda item: ((item.head_msg_id or 0) - (item.last_msg_id or 0), -item.id),
        )[-5:]
        sender = runtime.sender
        clock = time.monotonic()
        out[str(account_id)] = {
            "sources": len(sources),
            "used": sum(1 for item in sources if item.used),
            "hot": sum(1 for item in sources if item.used and item.hot_until > clock),
            # What the next round would ask about, in the order it would ask.
            "due": len(runtime._catchup_window()),
            "throttled_for": round(runtime.throttled_for(), 1),
            "pacer": {
                "download_rate": round(sender.download_pacer.rate, 1) if sender else None,
                "upload_rate": round(sender.upload_governor.pacer.rate, 1) if sender else None,
            },
            "worst_lag": [
                {
                    "id": item.id,
                    "title": item.title,
                    "lag": (item.head_msg_id or 0) - (item.last_msg_id or 0),
                }
                for item in reversed(behind)
                if (item.head_msg_id or 0) - (item.last_msg_id or 0) > 0
            ],
        }
    return out


@router.get("/thread")
@_telegram_errors
async def inspect_thread(
    account_id: int,
    channel_id: int,
    msg_id: int,
    limit: int = 200,
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Show a post's comment thread the way a rule would deliver it.

    The comment section of some channels carries the real content, so before a
    rule is pointed at such a channel it helps to see how many comments a post
    has, how they group into albums, and how many of them duplicate the teaser
    album of the post itself (those get dropped before sending).
    """
    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None or not runtime.client.is_connected():
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    client = runtime.client
    peer = await client.get_entity(PeerChannel(channel_id))
    post = await client.get_messages(peer, ids=msg_id)
    if post is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "message not found")

    album = [post]
    if getattr(post, "grouped_id", None):
        neighbours = await client.get_messages(peer, ids=list(range(max(1, msg_id - 9), msg_id + 10)))
        album = sorted(
            (item for item in neighbours if getattr(item, "grouped_id", None) == post.grouped_id),
            key=lambda item: item.id,
        )

    summary: dict[str, Any] = {
        "post": describe(post),
        "album": {"size": len(album), "ids": [item.id for item in album]},
        "has_discussion": False,
    }
    try:
        discussion = await client(functions.messages.GetDiscussionMessageRequest(peer=peer, msg_id=msg_id))
    except errors.MsgIdInvalidError:
        return summary
    chat = next(
        (item for item in (getattr(discussion, "chats", None) or []) if isinstance(item, types.Channel)),
        None,
    )
    if chat is None:
        return summary
    summary["has_discussion"] = True
    summary["chat"] = {"id": chat.id, "title": chat.title, "username": chat.username}

    comments = await _thread_messages(client, peer, msg_id, max(1, min(limit, 500)))
    seen = {key for key in (deliver._media_key(item) for item in album) if key}
    fresh: list[Any] = []
    duplicates = 0
    for message in sorted(comments, key=lambda item: item.id):
        key = deliver._media_key(message)
        if key and key in seen:
            duplicates += 1
            continue
        if key:
            seen.add(key)
        fresh.append(message)

    # Same rule as the sender: a comment thread is mostly spam, so only media is
    # forwarded and bare text replies are dropped.
    media = [message for message in fresh if not deliver._is_plain(message)]
    kinds: dict[str, int] = {}
    for message in media:
        kind = type(message.media).__name__ if message.media is not None else "text"
        kinds[kind] = kinds.get(kind, 0) + 1
    batches = deliver._pack_albums(media)
    summary.update(
        {
            "replies": getattr(getattr(post, "replies", None), "replies", None),
            "comments": len(comments),
            "duplicates_of_the_post": duplicates,
            "to_send": len(media),
            "dropped_text": len(fresh) - len(media),
            "kinds": kinds,
            # Total size matters: a post with 90 videos is hundreds of megabytes.
            "bytes": sum(int(getattr(getattr(message, "document", None), "size", 0) or 0) for message in media),
            "batches": [len(batch) for batch in batches],
            "sample": [
                {
                    "id": message.id,
                    "kind": type(message.media).__name__ if message.media is not None else "text",
                    "grouped_id": getattr(message, "grouped_id", None),
                    "size": int(getattr(getattr(message, "document", None), "size", 0) or 0),
                    "text": (message.message or "")[:60],
                }
                for message in media[:5]
            ],
        }
    )
    return summary


async def _thread_messages(client: Any, peer: Any, msg_id: int, limit: int) -> list[Any]:
    """Read a post's comments, oldest first, the way the sender does it."""
    out: list[Any] = []
    offset_id = 0
    while len(out) < limit:
        page = await client(
            functions.messages.GetRepliesRequest(
                peer=peer,
                msg_id=msg_id,
                offset_id=offset_id,
                offset_date=None,
                add_offset=0,
                limit=min(deliver.THREAD_PAGE, limit - len(out)),
                max_id=0,
                min_id=0,
                hash=0,
            )
        )
        batch = [item for item in (page.messages or []) if not isinstance(item, types.MessageService)]
        out.extend(batch)
        if len(page.messages or []) < deliver.THREAD_PAGE or not batch:
            break
        offset_id = page.messages[-1].id
    return out

@router.get("/channel")
@_telegram_errors
async def inspect_channel(
    account_id: int,
    channel_id: int,
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Flags of a channel that decide how content may be copied out of it.

    `latest` is the probe the catch-up loop uses to tell a quiet channel from one
    the account cannot read at all: `get_messages(limit=1)` costs one request and
    answers with nothing for the 24 dead sources of account 2, while `top_message`
    in the dialog list keeps advertising a head they will never reach.
    """
    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None or not runtime.client.is_connected():
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    entity = await runtime.client.get_entity(PeerChannel(channel_id))
    try:
        latest = await runtime.client.get_messages(entity, limit=1)
        history_error = None
    except Exception as exc:  # the error text is the answer
        latest = []
        history_error = f"{type(exc).__name__}: {exc}"
    full = await runtime.client(functions.channels.GetFullChannelRequest(entity))
    banned = getattr(full.full_chat, "banned_rights", None)
    return {
        "id": getattr(entity, "id", None),
        "title": getattr(entity, "title", None),
        "username": getattr(entity, "username", None),
        "noforwards": getattr(entity, "noforwards", None),
        "restricted": getattr(entity, "restricted", None),
        "scam": getattr(entity, "scam", None),
        "fake": getattr(entity, "fake", None),
        "megagroup": getattr(entity, "megagroup", None),
        "broadcast": getattr(entity, "broadcast", None),
        "join_to_send": getattr(entity, "join_to_send", None),
        "left": getattr(entity, "left", None),
        "slowmode_seconds": getattr(entity, "slowmode_seconds", None),
        "participants_count": getattr(entity, "participants_count", None),
        "latest": latest[0].id if latest else None,
        "history_error": history_error,
        "kicked": getattr(entity, "kicked", None),
        # Telegram's own explanation for withholding the channel, e.g. an age gate
        # or "this channel was banned for violating the rules". Empty for a channel
        # the account can read normally.
        "restriction_reason": [
            {
                "platform": getattr(item, "platform", None),
                "reason": getattr(item, "reason", None),
                "text": getattr(item, "text", None),
            }
            for item in (getattr(entity, "restriction_reason", None) or [])
        ],
        # Set when the channel itself blocks this account from reading; explains a
        # dead source that carries no age gate at all.
        "banned_from_viewing": bool(getattr(banned, "view_messages", False)),
        "banned_until": utc_iso(getattr(banned, "until_date", None)),
    }


@router.get("/spam")
@_telegram_errors
async def spam_preview(
    route_id: int | None = None,
    text: str | None = None,
    limit: int = 30,
    runtimes: RuntimeManager = Depends(get_runtimes),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Score text or a route's recent deliveries without sending anything.

    A filter that drops posts is only acceptable if the operator can see what it
    would drop on their own traffic first. With `text` the endpoint scores pasted
    copy directly; without it, the newest delivered messages of one route are
    re-read, so a rule set can be judged before it is switched on.
    """
    import asyncio

    async with db.read() as session:
        route = None
        if route_id is not None:
            route = (await session.execute(select(Route).where(Route.id == route_id))).scalar_one_or_none()
            if route is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "route not found")
        threshold = spam.threshold(route.filter_json) if route is not None else spam.AD_SCORE

        if text is not None and text.strip():
            verdict = spam.classify(
                text,
                kind="text",
                off=spam.off_rules(route.filter_json) if route is not None else (),
                allow=spam.allow_domains(route.filter_json) if route is not None else (),
            )
            return {
                "route_id": route_id,
                "text": text[:500],
                "score": verdict.score,
                "threshold": threshold,
                "blocked": verdict.blocked_at(threshold),
                "label": verdict.label,
                "rules": list(verdict.rules),
            }
        if route is None:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "route_id or text is required")
        account_id = route.account_id
        rows = (
            await session.execute(
                select(Delivery.src_channel_id, Delivery.src_msg_id)
                .where(Delivery.route_id == route_id, Delivery.status == D_SENT)
                .order_by(Delivery.id.desc())
                .limit(max(1, min(limit, 60)))
            )
        ).all()

    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None or not runtime.client.is_connected():
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")

    entities: dict[int, Any] = {}
    dropped: list[dict[str, Any]] = []
    kept: list[dict[str, Any]] = []
    for channel_id, msg_id in rows:
        entity = entities.get(channel_id)
        if entity is None:
            entity = await runtime.client.get_entity(PeerChannel(channel_id))
            entities[channel_id] = entity
        message = await runtime.client.get_messages(entity, ids=msg_id)
        await asyncio.sleep(0.2)
        if message is None:
            continue
        text = getattr(message, "message", "") or ""
        verdict = spam.classify(
            text,
            entities=getattr(message, "entities", None) or [],
            kind=media_kind(message),
            off=spam.off_rules(route.filter_json),
            allow=spam.allow_domains(route.filter_json),
        )
        item = {
            "channel_id": channel_id,
            "msg_id": msg_id,
            "score": verdict.score,
            "label": verdict.label,
            "rules": list(verdict.rules),
            "text": text[:160],
        }
        (dropped if verdict.blocked_at(threshold) else kept).append(item)

    return {
        "route_id": route_id,
        "account_id": account_id,
        "enabled": spam.enabled(route.filter_json, get_settings().ad_filter),
        "threshold": threshold,
        "sampled": len(dropped) + len(kept),
        "dropped": len(dropped),
        "kept": len(kept),
        "examples": {"dropped": dropped[:15], "kept": kept[:5]},
    }


@router.get("/speed")
@_telegram_errors
async def download_speed(
    account_id: int,
    channel_id: int,
    msg_id: int,
    streams: int = 8,
    depth: int = 1,
    seconds: float = 15.0,
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Time one file at a given stream and depth split.

    Only two samples taken back to back on the same file are comparable: the queue
    decides how much of the account budget the probe really gets, and it changes
    minute by minute.
    """
    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None or not runtime.client.is_connected():
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    sender = runtime.sender
    if sender is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "account has no sender yet")
    entity = await runtime.client.get_entity(PeerChannel(channel_id))
    message = await runtime.client.get_messages(entity, ids=msg_id)
    if message is None or getattr(message, "media", None) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "message has no media")
    result = await speed.measure(
        sender,
        message,
        streams=max(1, min(streams, 32)),
        depth=max(1, min(depth, 8)),
        seconds=max(1.0, min(seconds, 60.0)),
    )
    return {"account_id": account_id, "channel_id": channel_id, "msg_id": msg_id, **result}


@router.get("/cdn")
@_telegram_errors
async def cdn_probe(
    account_id: int,
    channel_id: int,
    msg_id: int,
    offset: int = 0,
    length: int = 512 * 1024,
    cdn: bool = True,
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Ask for one chunk with CDN redirects allowed and report who answered.

    Media in a far data centre can trickle over the direct connection while the
    same bytes are quick from an edge server, so "is this file on a CDN" has to be
    measured rather than guessed. A redirect answer carries the CDN data centre
    and an encrypted token; a plain answer carries the bytes themselves.
    """
    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None or not runtime.client.is_connected():
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    entity = await runtime.client.get_entity(PeerChannel(channel_id))
    message = await runtime.client.get_messages(entity, ids=msg_id)
    if message is None or getattr(message, "media", None) is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "message has no media")
    dc_id, location = utils.get_input_location(message.media)
    size = max(4096, min(int(length), 512 * 1024))
    sender = await runtime.client._borrow_exported_sender(dc_id or runtime.client.session.dc_id)
    try:
        started = time.monotonic()
        result = await sender.send(
            functions.upload.GetFileRequest(
                location=location, offset=max(0, int(offset)), limit=size, cdn_supported=bool(cdn)
            )
        )
        elapsed = time.monotonic() - started
    finally:
        await runtime.client._return_exported_sender(sender)
    payload = {"kind": type(result).__name__, "dc_id": dc_id, "seconds": round(elapsed, 3), "cdn": bool(cdn)}
    if isinstance(result, types.upload.FileCdnRedirect):
        payload.update(
            {
                "cdn_dc": result.dc_id,
                "token_len": len(result.file_token or b""),
                "bytes": len(result.encryption_key or b""),
            }
        )
    else:
        payload["bytes"] = len(getattr(result, "bytes", b"") or b"")
    return payload


@router.get("/upload")
@_telegram_errors
async def upload_speed(
    account_id: int,
    mb: int = 64,
    streams: int = 16,
    gate: bool = True,
    governor: bool = False,
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Time an upload of `mb` megabytes of filler at a given stream count.

    The download probe cannot answer this: uploads leave the box and are stored by
    Telegram, and the account's upload gate is shared with whatever the queue is
    already streaming, so the number only means something next to a running queue.
    """
    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None or not runtime.client.is_connected():
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    sender = runtime.sender
    if sender is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "account has no sender yet")
    size = max(1, min(mb, 512)) * 1024 * 1024
    block = b"\0" * (1024 * 1024)
    handle, path = tempfile.mkstemp(prefix="upload-probe-", suffix=".bin")
    try:
        with os.fdopen(handle, "wb") as file:
            for _ in range(size // len(block)):
                file.write(block)
        started = time.monotonic()
        result = await uploader.upload_file(
            sender.client,
            path,
            streams=max(1, min(streams, 32)),
            gate=sender.upload_gate if gate else None,
            governor=sender.upload_governor if governor else None,
        )
        elapsed = max(time.monotonic() - started, 1e-6)
    finally:
        os.unlink(path)
    return {
        "account_id": account_id,
        "bytes": size,
        "streams": max(1, min(streams, 32)),
        "gate": gate,
        "governor": governor,
        "rate": round(sender.upload_governor.pacer.rate, 1),
        "seconds": round(elapsed, 3),
        "mbps": round(size / elapsed / 1024 / 1024, 2),
        "parts": getattr(result, "parts", None),
    }

