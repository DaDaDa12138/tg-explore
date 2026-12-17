"""Parallel uploads.

Telethon's `upload_file` sends file parts strictly one after another, so a large
video only ever uses a single stream and sits idle between round trips. The very
same `SaveBigFilePart` requests can be issued over several streams at once; this
module does that for files above Telegram's 10 MB "big file" threshold and falls
back to Telethon for everything smaller (small files need an MD5 checksum, which
only makes sense when the parts arrive in order).
"""

from __future__ import annotations

import asyncio
import io
import logging
import os
from contextlib import nullcontext
from typing import Callable

from telethon import helpers
from telethon.errors import FloodError, RPCError
from telethon.tl import types
from telethon.tl.functions.upload import SaveBigFilePartRequest

from app.utils import human_bytes

log = logging.getLogger(__name__)

# Telegram switches from saveFilePart to saveBigFilePart above this size.
BIG_FILE_BYTES = 10 * 1024 * 1024
# How often a single part may be retried before the whole upload fails. A 4 GB
# file is thousands of round trips over a link that is already busy; three
# hiccups in one part used to be enough to throw away an hour of progress.
PART_RETRIES = 6
# Flood waits are not "the network hiccupped": the part is fine, the account just
# has to slow down, so they get a budget of their own instead of eating the three
# transient retries (a 1000-part file collects a dozen of them).
FLOOD_RETRIES = 20
# Longest FloodWait we sit through per part; longer waits go back to the queue.
MAX_FLOOD_SLEEP = 60
# Hard cap so a bad setting cannot open a hundred connections.
MAX_STREAMS = 16
# Keep a bounded sliding window of upload tasks.  Creating one task per 512 KiB
# part up front would allocate ~7,800 tasks for a 4 GiB video; the semaphore
# alone only limits concurrent requests, not queued coroutine objects.
UPLOAD_WINDOW_FACTOR = 2
# Telegram accepts up to 512 KB per part. Telethon picks 128 KB for files up to
# 100 MB and 256 KB up to 750 MB, which turns a 99 MB video into 794 round trips
# and halves the throughput; a fixed 512 KB part keeps the count four times lower.
PART_SIZE = 512 * 1024

Progress = Callable[[int, int], None]


class UploadError(RuntimeError):
    """A file part could not be stored on Telegram's side."""


async def upload_file(
    client,
    path: str,
    *,
    streams: int = 4,
    progress: Progress | None = None,
    governor=None,
    meter=None,
    gate=None,
):
    """Upload `path` and return a handle usable by `send_file`/`UploadMediaRequest`.

    Files above 10 MB are split into parts that are sent over `streams`
    concurrent connections; smaller files go through Telethon unchanged.
    """
    size = os.path.getsize(path)
    if size <= BIG_FILE_BYTES or streams <= 1:
        # Small files go through Telethon one part at a time; the account gate still
        # applies, so they cannot pile on top of the big files' streams.
        async with (gate if gate is not None else nullcontext()):
            handle = await client.upload_file(path, progress_callback=progress)
        if meter is not None:
            meter(size)
        return handle
    return await _upload_big(
        client,
        path,
        size,
        streams=streams,
        progress=progress,
        governor=governor,
        meter=meter,
        gate=gate,
    )


async def upload_range(
    client,
    path: str,
    offset: int,
    length: int,
    *,
    name: str = "file",
    streams: int = 4,
    progress: Progress | None = None,
    governor=None,
    meter=None,
    gate=None,
):
    """Upload one byte range of `path` as an independent Telegram document.

    The media library stores a large file as several documents. Each document is
    an ordinary upload: the same 512 KB parts, the same account gate and the same
    flood governor, only the base offset differs. A range that fits in one small
    file goes through Telethon (it needs the MD5 of the whole part); a larger one
    is uploaded part by part with `pread`, exactly like `upload_file`.
    """
    if length <= 0:
        raise UploadError("empty upload range")
    size = os.path.getsize(path)
    if offset < 0 or offset + length > size:
        raise UploadError(
            f"range {offset}+{length} is outside {os.path.basename(path)} ({size} bytes)"
        )
    if length <= BIG_FILE_BYTES:
        with open(path, "rb") as handle:
            handle.seek(offset)
            data = handle.read(length)
        if len(data) != length:
            raise UploadError(f"short read at {offset}: {len(data)} of {length} bytes")
        async with (gate if gate is not None else nullcontext()):
            uploaded = await client.upload_file(
                io.BytesIO(data), file_name=name, progress_callback=progress
            )
        if meter is not None:
            meter(length)
        return uploaded
    return await _upload_big_range(
        client,
        path,
        offset,
        length,
        name=name,
        streams=streams,
        progress=progress,
        governor=governor,
        meter=meter,
        gate=gate,
    )


async def save_part(
    client,
    file_id: int,
    index: int,
    part_count: int,
    data: bytes,
    *,
    name: str = "file",
    governor=None,
    meter=None,
    gate=None,
) -> int:
    """Store one part of a big file; returns how many flood waits it survived.

    Telegram counts big-file parts against the account, and a non-premium account
    that asks for too many at once gets FloodPremiumWaitError ("A wait of 3
    seconds is required in non-premium accounts"). That class is a FloodError but
    **not** a FloodWaitError, so it must be caught by its own branch or the part
    retries after a second and keeps collecting penalties.

    With a `governor` the wait is the account's, not this part's: every stream
    stops asking for the same window and the pacer spaces them afterwards. Sleeping
    here instead would let eight streams wake at the same instant and collect eight
    fresh penalties, which is how one 1 GB upload accumulated 328 of them.
    """
    throttled = 0
    transient = 0

    async def retry_part(reason: object) -> bool:
        """Count a transient hiccup; False once the part has used its budget."""
        nonlocal transient
        transient += 1
        if transient >= PART_RETRIES:
            return False
        log.warning("upload part %d/%d of %s failed (%s); retrying", index + 1, part_count, name, reason)
        await asyncio.sleep(min(transient * 2, 30))
        return True

    while True:
        if governor is not None:
            await governor.wait()
        try:
            # The gate is the account's, not this file's: every stream of every file
            # queues on the same sixteen slots, so a second thread cannot double the
            # number of parts Telegram is asked to store at once.
            async with (gate if gate is not None else nullcontext()):
                stored = await client(SaveBigFilePartRequest(file_id, index, part_count, data))
        except FloodError as exc:
            seconds = int(getattr(exc, "seconds", 0) or 0)
            if seconds > MAX_FLOOD_SLEEP or throttled >= FLOOD_RETRIES:
                raise
            throttled += 1
            if governor is not None:
                if governor.on_flood(seconds):
                    log.info("upload of %s is throttled for %ss; holding every stream back", name, seconds)
                else:
                    log.debug("upload of %s joins the running throttle window", name)
            else:
                log.debug("upload of %s is throttled for %ss; waiting", name, seconds)
                await asyncio.sleep(seconds + 1)
            continue
        except (RPCError, ConnectionError, TimeoutError) as exc:
            if not await retry_part(exc):
                raise
            continue
        except ValueError as exc:
            # Telethon turns "the request failed N times" into a bare ValueError.
            if "unsuccessful" not in str(exc) or not await retry_part(exc):
                raise
            continue
        if not stored:
            # A refused part is Telegram declining this one part, not the file:
            # it happens when a retry races the part that already landed.
            if not await retry_part("Telegram refused part %d" % index):
                raise UploadError(f"Telegram refused part {index} of {name}")
            continue
        if governor is not None:
            governor.on_clean()
        if meter is not None:
            meter(len(data))
        return throttled


async def _run_part_tasks(part_count: int, window: int, send_part) -> None:
    """Run upload parts with at most ``window`` pending tasks.

    ``send_part`` is an async callable taking the part index.  A failure cancels
    every still-pending task before propagating, so a failed part never leaves
    detached uploads running in the background.
    """
    pending: set[asyncio.Task] = set()
    limit = max(1, int(window))
    try:
        for index in range(int(part_count)):
            pending.add(asyncio.create_task(send_part(index)))
            if len(pending) >= limit:
                done, _ = await asyncio.wait(
                    pending, return_when=asyncio.FIRST_COMPLETED
                )
                for task in done:
                    pending.discard(task)
                    task.result()
        if pending:
            await asyncio.gather(*pending)
    except BaseException:
        for task in pending:
            task.cancel()
        await asyncio.gather(*pending, return_exceptions=True)
        raise


async def _upload_big(
    client,
    path: str,
    size: int,
    *,
    streams: int,
    progress: Progress | None,
    governor=None,
    meter=None,
    gate=None,
):
    part_size = min(PART_SIZE, max(1, size))
    part_count = (size + part_size - 1) // part_size
    file_id = helpers.generate_random_long()
    name = os.path.basename(path) or str(file_id)
    streams = max(1, min(int(streams), MAX_STREAMS))
    log.info(
        "uploading %s (%s) in %d parts over %d streams", name, human_bytes(size), part_count, streams
    )

    sent = 0
    throttled = 0
    semaphore = asyncio.Semaphore(streams)
    handle = os.open(path, os.O_RDONLY)

    async def send_part(index: int) -> None:
        nonlocal sent, throttled
        offset = index * part_size
        length = min(part_size, size - offset)
        async with semaphore:
            # `pread` needs no seek, so concurrent readers cannot race on the offset.
            data = os.pread(handle, length, offset)
            if len(data) != length:
                raise UploadError(f"short read at part {index}: {len(data)} of {length} bytes")
            # Read the result first: a suspended `throttled += await ...` would load the
            # counter before the wait and drop a concurrent stream's increment.
            waited = await save_part(
                client,
                file_id,
                index,
                part_count,
                data,
                name=name,
                governor=governor,
                meter=meter,
                gate=gate,
            )
            throttled += waited
            sent += length
            if progress is not None:
                progress(sent, size)

    try:
        await _run_part_tasks(part_count, streams * UPLOAD_WINDOW_FACTOR, send_part)
    finally:
        os.close(handle)
    if throttled:
        # One line per file instead of one per penalty: a 1000-part video collects a
        # dozen of them and each used to be a warning in the log.
        log.info("uploaded %s (%s) in %d parts (%d flood waits)", name, human_bytes(size), part_count, throttled)
    else:
        log.info("uploaded %s (%s) in %d parts", name, human_bytes(size), part_count)
    return types.InputFileBig(file_id, part_count, name)


async def _upload_big_range(
    client,
    path: str,
    base_offset: int,
    length: int,
    *,
    name: str,
    streams: int,
    progress: Progress | None,
    governor=None,
    meter=None,
    gate=None,
):
    """`_upload_big` for a slice: every part is read at `base_offset + index * size`."""
    part_size = min(PART_SIZE, max(1, length))
    part_count = (length + part_size - 1) // part_size
    file_id = helpers.generate_random_long()
    streams = max(1, min(int(streams), MAX_STREAMS))
    log.info(
        "uploading %s range %d+%d (%s) in %d parts over %d streams",
        name,
        base_offset,
        length,
        human_bytes(length),
        part_count,
        streams,
    )

    sent = 0
    throttled = 0
    semaphore = asyncio.Semaphore(streams)
    handle = os.open(path, os.O_RDONLY)

    async def send_part(index: int) -> None:
        nonlocal sent, throttled
        offset = base_offset + index * part_size
        part_length = min(part_size, length - index * part_size)
        async with semaphore:
            data = os.pread(handle, part_length, offset)
            if len(data) != part_length:
                raise UploadError(
                    f"short read at part {index} ({offset}): {len(data)} of {part_length} bytes"
                )
            waited = await save_part(
                client,
                file_id,
                index,
                part_count,
                data,
                name=name,
                governor=governor,
                meter=meter,
                gate=gate,
            )
            throttled += waited
            sent += part_length
            if progress is not None:
                progress(sent, length)

    try:
        await _run_part_tasks(part_count, streams * UPLOAD_WINDOW_FACTOR, send_part)
    finally:
        os.close(handle)
    if throttled:
        log.info(
            "uploaded %s range (%s) in %d parts (%d flood waits)",
            name,
            human_bytes(length),
            part_count,
            throttled,
        )
    else:
        log.info("uploaded %s range (%s) in %d parts", name, human_bytes(length), part_count)
    return types.InputFileBig(file_id, part_count, name)
