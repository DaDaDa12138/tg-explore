"""Capture one attachment into the object store.

Two things happen in one download: the original (when it is small enough to keep and
the operator wants it) and the small copy every reader gets. Doing them together is
what makes this cheap — a picture is read from Telegram once, no matter how many
readers ask for it later.

The download deliberately happens *outside* any database session: the project has a
single writer, and holding it across a multi-megabyte read would stall every delivery
that wants to record a message.
"""
from __future__ import annotations

import logging
from typing import Any

from telethon import errors

from app.rss import assets
from app.rss import media as rss_media
from app.telegram import thumbs

log = logging.getLogger(__name__)

#: 256 KB is a legal `upload.getFile` length (4096 * 2^6) and keeps a 4 MB picture to
#: sixteen requests instead of one oversized one.
CHUNK = 256 * 1024


async def _read_all(sender: Any, message: Any, size: int) -> bytes:
    """Read the whole file, or as much as Telegram is willing to hand over."""
    buffer = bytearray()
    while len(buffer) < size:
        want = min(CHUNK, size - len(buffer))
        chunk = await sender.read_range(message, len(buffer), want)
        if not chunk:
            break
        buffer.extend(chunk[:want])
    return bytes(buffer)


async def _read_exact(sender: Any, message: Any, size: int) -> bytes:
    """Read `size` bytes, asking twice before believing the file is shorter.

    A truncated picture is worse than no picture: it would be stored under its own
    digest and then served forever as a broken image. One retry covers the ordinary
    cause (a range request that came back empty under load); a second short answer
    means the file really is not that long and the caller must not store it.
    """
    data = await _read_all(sender, message, size)
    if len(data) < size:
        log.debug("rss media read came back short (%s of %s bytes); reading again", len(data), size)
        data = await _read_all(sender, message, size)
    return data


def _poster_kind(entry: dict) -> bool:
    return (entry.get("kind") or "") in ("video", "gif")


def _picture(entry: dict) -> bool:
    """Whether the bytes themselves are an image Pillow can scale.

    A PNG sent as a file counts; a PDF or an archive does not, and trying to decode
    one is both wasted work and a warning in the log on every capture.
    """
    if (entry.get("kind") or "") == "photo":
        return True
    return str(entry.get("mime") or "").lower().startswith("image/")


def _wants_original(settings: Any, entry: dict) -> bool:
    if not getattr(settings, "rss_keep_originals", True):
        return False
    if _poster_kind(entry):
        return False
    return int(entry.get("size") or 0) <= int(settings.rss_original_max_bytes_per_file)


async def _fetch(
    *,
    runtime: Any,
    feed: Any,
    item: Any,
    index: int,
    entry: dict,
    settings: Any,
    have_thumb: bool,
    have_orig: bool,
) -> list[dict]:
    """Read the attachment and describe the objects worth storing.

    No database here: the caller opens a write session only to register the result.
    """
    if have_thumb and (have_orig or not _wants_original(settings, entry)):
        return []
    channel_id = int(item.src_channel_id)
    msg_id = int(entry.get("msg") or item.src_msg_id)
    plans: list[dict] = []

    if _poster_kind(entry):
        # A video's still frame is a few kilobytes and Telegram already has it: no
        # reason to pull a 1.5 GB file to make a thumbnail.
        try:
            data = await thumbs.fetch(runtime, channel_id, msg_id)
        except thumbs.ThumbUnavailable as exc:
            log.debug("rss media %s/%s: no poster (%s)", item.id, index, exc)
            return []
        except errors.FloodError:
            raise
        plans.append({"variant": assets.THUMB, "data": data, "ext": "jpg", "mime": "image/jpeg"})
        return plans

    size = int(entry.get("size") or 0)
    if size <= 0:
        return []
    if size > int(settings.rss_media_max_bytes):
        # The feed will not embed it at all, so there is nothing to store.
        return []

    message = await rss_media.resolve(runtime, channel_id, msg_id)
    if message is None:
        return []
    live = rss_media.payload_size(message)
    if live <= 0:
        return []
    try:
        async with rss_media.gate_for(runtime):
            data = await _read_exact(runtime.sender, message, live)
    except errors.FloodError:
        raise
    except Exception as exc:  # one broken picture must not stop the feed
        log.warning("rss media %s/%s could not be read: %s", item.id, index, exc)
        return []
    if len(data) < live:
        log.warning("rss media %s/%s came back short (%s of %s bytes)", item.id, index, len(data), live)
        return []

    mime = str(entry.get("mime") or "")
    if _wants_original(settings, entry):
        ext, stored_mime = assets.extension_for(mime, entry.get("name"))
        plans.append(
            {
                "variant": assets.ORIG,
                "data": data,
                "ext": ext,
                "mime": stored_mime,
                "width": int(entry.get("w") or 0) or None,
                "height": int(entry.get("h") or 0) or None,
                "expires_at": assets.original_expiry(settings),
            }
        )
    if not have_thumb:
        if _picture(entry):
            made = assets.make_thumb(
                data, side=int(settings.rss_thumb_side), quality=int(settings.rss_thumb_quality)
            )
            if made is None:
                # A picture Pillow cannot decode still has an original, and a reader can
                # download that; refusing the whole slot would lose both copies.
                return plans
            small, ext, mime, width, height = made
            plans.append(
                {
                    "variant": assets.THUMB,
                    "data": small,
                    "ext": ext,
                    "mime": mime,
                    "width": width,
                    "height": height,
                }
            )
        elif entry.get("thumb"):
            # A PDF has no pixels to scale: its preview lives on Telegram, and asking
            # Pillow for one only ever answered "cannot identify image file". The feed
            # advertises <media:thumbnail> whenever the entry carries a preview, so the
            # poster is what that URL should serve.
            try:
                poster = await thumbs.fetch(runtime, channel_id, msg_id)
            except thumbs.ThumbUnavailable as exc:
                log.debug("rss media %s/%s: no preview (%s)", item.id, index, exc)
            except errors.FloodError:
                raise
            else:
                plans.append(
                    {
                        "variant": assets.THUMB,
                        "data": poster,
                        "ext": "jpg",
                        "mime": "image/jpeg",
                    }
                )
    return plans


async def capture_attachment(
    db: Any,
    *,
    runtime: Any,
    feed: Any,
    item: Any,
    index: int,
    entry: dict,
    settings: Any,
) -> bool:
    """Store the small copy (and the original, when allowed) of one attachment.

    Idempotent: a slot that already holds a small copy is left alone, so a warm pass
    that runs twice costs nothing.
    """
    async with db.read() as session:
        have_thumb = await assets.slot(session, feed.id, item.id, index, assets.THUMB) is not None
        have_orig = await assets.slot(session, feed.id, item.id, index, assets.ORIG) is not None
    plans = await _fetch(
        runtime=runtime,
        feed=feed,
        item=item,
        index=index,
        entry=entry,
        settings=settings,
        have_thumb=have_thumb,
        have_orig=have_orig,
    )
    if not plans:
        return have_thumb
    channel_id = int(item.src_channel_id)
    msg_id = int(entry.get("msg") or item.src_msg_id)
    async with db.write() as session:
        for plan in plans:
            await assets.register(
                session,
                url=db.url,
                settings=settings,
                feed_id=feed.id,
                item_id=item.id,
                channel_id=channel_id,
                msg_id=msg_id,
                idx=index,
                **plan,
            )
    return True
