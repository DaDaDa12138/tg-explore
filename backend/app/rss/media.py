"""Serve a feed item's file to a podcast client without ever writing it to disk.

An RSS reader asks for `Range: bytes=0-` and stops when it has had enough; a 1.5 GB
video must not land in `/data` because somebody subscribed. So the proxy resolves the
source message once (cached for a few minutes), then streams the requested window
through the account's own gate and pacer: a subscriber is a *reader* of the account,
not a reason to break its download budget.
"""
from __future__ import annotations

import asyncio
import logging
import time
from typing import Any, AsyncIterator

from telethon.tl import types

from app.pipeline import transform
from app.pipeline.deliver import DOWNLOAD_CHUNK

log = logging.getLogger(__name__)

#: A message is resolved once per TTL instead of once per range request: a player
#: opens a dozen connections for the same file.
RESOLVE_TTL = 300.0
MAX_CACHED = 512

_cache: dict[tuple[int, int, int], tuple[float, types.Message]] = {}
_gates: dict[int, asyncio.Semaphore] = {}


class RangeNotSatisfiable(Exception):
    """The requested range cannot be honoured (416 to the client)."""


def parse_range(header: str | None, size: int) -> tuple[int, int] | None:
    """Parse a single `Range` header into an inclusive (start, end).

    Returns None when there is no usable header (the caller then sends the whole
    file). Only one range is honoured: multi-range answers need multipart bodies and
    no feed reader has ever asked for one.
    """
    if not header or size <= 0:
        return None
    value = header.strip()
    if not value.lower().startswith("bytes="):
        return None
    spec = value.split("=", 1)[1].split(",")[0].strip()
    if "-" not in spec:
        raise RangeNotSatisfiable(spec)
    first, _, last = spec.partition("-")
    try:
        if not first:  # suffix form: the last N bytes
            length = int(last)
            if length <= 0:
                raise RangeNotSatisfiable(spec)
            start, end = max(0, size - length), size - 1
        else:
            start = int(first)
            end = int(last) if last else size - 1
    except ValueError as exc:
        raise RangeNotSatisfiable(spec) from exc
    if start < 0 or start > end or start >= size:
        raise RangeNotSatisfiable(spec)
    return start, min(end, size - 1)


def gate_for(runtime: Any) -> asyncio.Semaphore:
    """At most a couple of subscriber reads at a time, per account."""
    settings = getattr(runtime, "settings", None)
    limit = max(1, int(getattr(settings, "rss_media_concurrency", 2) or 1))
    gate = _gates.get(int(runtime.account_id))
    if gate is None or getattr(gate, "_tgcopy_limit", None) != limit:
        gate = asyncio.Semaphore(limit)
        gate._tgcopy_limit = limit  # type: ignore[attr-defined]
        _gates[int(runtime.account_id)] = gate
    return gate


def peer_for(runtime: Any, channel_id: int) -> Any:
    source = getattr(runtime, "sources", {}).get(int(channel_id))
    access_hash = int(getattr(source, "access_hash", 0) or 0)
    if access_hash:
        return types.InputPeerChannel(channel_id=int(channel_id), access_hash=access_hash)
    # The session cache can still resolve a bare id; a zero access hash cannot.
    return int(channel_id)


async def resolve(runtime: Any, channel_id: int, msg_id: int) -> types.Message | None:
    key = (int(runtime.account_id), int(channel_id), int(msg_id))
    hit = _cache.get(key)
    if hit is not None and hit[0] > time.monotonic():
        return hit[1]
    # One GetHistory per uncached item, and a reader can ask for a hundred items in a
    # row: take the account's history budget like any other history read.
    pace = getattr(runtime, "pace_history", None)
    if pace is not None:
        await pace()
    message = await runtime.client.get_messages(peer_for(runtime, channel_id), ids=int(msg_id))
    if message is None:
        return None
    if len(_cache) > MAX_CACHED:
        now = time.monotonic()
        for stale in [k for k, (expires, _) in _cache.items() if expires <= now]:
            _cache.pop(stale, None)
        if len(_cache) > MAX_CACHED:  # still full: this cache is only an optimisation
            _cache.clear()
    _cache[key] = (time.monotonic() + RESOLVE_TTL, message)
    return message


def payload_size(message: Any) -> int:
    """Bytes of the file this message still carries, 0 when it carries none.

    A message is not frozen: the channel can replace its photo with a link, and
    Telegram then hands back a MessageMediaWebPage — a media object with no file
    behind it. Whoever streams the message has to ask this *before* writing the
    response head, or the failure lands in the middle of a 200.
    """
    # The media object decides, not Message.photo: Telethon's helper also answers for a
    # web preview that happens to carry a picture, and such a message cannot be cast to
    # a file location at all -- asking the helper would promise bytes that do not exist.
    media = getattr(message, "media", None)
    if isinstance(media, types.MessageMediaPhoto):
        # Must match what the download serves, so this goes through the same helper the
        # sender uses; `file.size` would answer with the biggest variant instead.
        return transform.media_size(message)
    if isinstance(media, types.MessageMediaDocument):
        return int(getattr(media.document, "size", 0) or 0)
    return 0


async def read_prefix(sender: Any, message: types.Message, start: int, want: int) -> bytes:
    """Read up to `want` bytes from `start`, asking from a chunk boundary.

    Telegram only accepts a `GetFile` limit that is a 4 KB power-of-two multiple, and
    Telethon works around an unaligned offset by computing a limit that is illegal
    (`LimitInvalidError: An invalid limit was provided`). Every read therefore starts
    on a DOWNLOAD_CHUNK boundary and the bytes in front of `start` are dropped here.
    """
    base = start - (start % DOWNLOAD_CHUNK)
    data = await sender.read_range(message, base, DOWNLOAD_CHUNK)
    skip = start - base
    return data[skip: skip + want]


async def stream(sender: Any, message: types.Message, start: int, end: int) -> AsyncIterator[bytes]:
    """Yield `message`'s bytes from `start` to `end` inclusive."""
    offset = start
    while offset <= end:
        base = offset - (offset % DOWNLOAD_CHUNK)
        data = await sender.read_range(message, base, DOWNLOAD_CHUNK)
        if not data:
            return
        skip = offset - base
        if skip >= len(data):
            return
        # Telegram rounds a request up to the nearest legal 4 KB power of two, so the
        # tail of a range comes back longer than asked. Yielding the extra bytes would
        # break the declared Content-Length and reset the HTTP/2 stream.
        piece = data[skip: skip + (end - offset + 1)]
        if not piece:
            return
        yield piece
        offset += len(piece)


def forget(account_id: int | None = None) -> None:
    if account_id is None:
        _cache.clear()
        return
    for key in [k for k in _cache if k[0] == int(account_id)]:
        _cache.pop(key, None)
