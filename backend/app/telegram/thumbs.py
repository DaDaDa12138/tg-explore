"""Cached thumbnails, so the delivery list can show what was sent.

The delivery list only knows channel ids and message ids; the source message may be
months old, so asking Telegram on every row is not an option. The first request for
a row fetches the largest static thumbnail once, writes it under
`data_dir/thumbs/<account>/<channel>/<msg>.jpg` and every later request is a file
read. One fetch at a time per account: a thumbnail must never compete with a real
upload for the account's quota.
"""
from __future__ import annotations

import asyncio
import logging
import time
from io import BytesIO
from pathlib import Path
from typing import Any

from telethon.tl import types

from app.config import Settings

log = logging.getLogger(__name__)


class ThumbUnavailable(Exception):
    """No thumbnail can be produced for this delivery (404 to the client)."""


def thumb_path(settings: Settings, account_id: int, channel_id: int, msg_id: int) -> Path:
    return settings.data_dir / "thumbs" / str(account_id) / str(channel_id) / f"{msg_id}.jpg"


def cached(settings: Settings, account_id: int, channel_id: int, msg_id: int) -> bytes | None:
    path = thumb_path(settings, account_id, channel_id, msg_id)
    try:
        if path.is_file():
            data = path.read_bytes()
            return data or None
    except OSError:
        return None
    return None


async def fetch(runtime: Any, channel_id: int, msg_id: int) -> bytes:
    """Return the thumbnail bytes, fetching and caching them on first use."""
    settings: Settings = runtime.settings
    data = cached(settings, runtime.account_id, channel_id, msg_id)
    if data is not None:
        return data
    if runtime.client is None:
        raise ThumbUnavailable("account is not connected")

    gate = runtime.thumb_gate
    if gate is None:
        gate = runtime.thumb_gate = asyncio.Semaphore(1)
    source = runtime.sources.get(channel_id)
    peer = types.InputPeerChannel(
        channel_id=int(channel_id), access_hash=int(getattr(source, "access_hash", 0) or 0)
    )
    async with gate:
        # Another request may have filled the cache while this one waited.
        data = cached(settings, runtime.account_id, channel_id, msg_id)
        if data is not None:
            return data
        sender = runtime.sender
        if sender is not None:
            await sender.download_pacer.wait()
        message = await runtime.client.get_messages(peer, ids=int(msg_id))
        if message is None:
            raise ThumbUnavailable("source message is gone")
        buffer = BytesIO()
        try:
            await runtime.client.download_media(message, file=buffer, thumb=-1)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # reported as 404/429 by the caller
            raise ThumbUnavailable(str(exc)) from exc
        data = buffer.getvalue()
        # A thumbnail is small but it is still a GetFile: count it, and attribute it
        # to no rule (the console shows it as unattributed traffic).
        meter = getattr(runtime, "meter", None)
        if meter is not None and data:
            try:
                meter.add(int(runtime.account_id), len(data), 0)
            except Exception as exc:
                log.debug("traffic meter rejected a thumbnail: %s", exc)

    if not data:
        raise ThumbUnavailable("message has no thumbnail")
    path = thumb_path(settings, runtime.account_id, channel_id, msg_id)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(".part")
        temp.write_bytes(data)
        temp.replace(path)
    except OSError as exc:
        # A read-only volume must not break the UI; the bytes are still returned.
        log.debug("could not cache thumbnail %s: %s", path, exc)
    return data


def prune(settings: Settings, days: int) -> int:
    """Delete cached thumbnails older than `days` (0 keeps everything)."""
    if days <= 0:
        return 0
    root = settings.data_dir / "thumbs"
    if not root.is_dir():
        return 0
    cutoff = time.time() - days * 86400
    removed = 0
    for path in root.rglob("*.jpg"):
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    if removed:
        log.info("maintenance: pruned %s cached thumbnail(s)", removed)
    return removed
