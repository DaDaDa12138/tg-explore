"""The three delivery strategies: forward, copy (server-side reuse), reupload."""
from __future__ import annotations

import asyncio
import itertools
import logging
import mimetypes
import os
import shutil
import tempfile
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Sequence

from telethon import TelegramClient, errors, helpers, utils
from telethon.errors import PhotoExtInvalidError, PhotoInvalidDimensionsError, PhotoSaveFileInvalidError
from telethon.tl import functions, types

from app.db.models import REGULAR_UPLOAD_BYTES
from app.obs import traffic
from app.pipeline import spam
from app.pipeline.transform import (
    Transform,
    blocked_reason,
    clamp_text,
    item_filter_reason,
    media_kind,
    media_size,
    mirrors_media,
    post_video_reason,
    render_template,
    text_filter_reason,
    utf16_len,
    video_cap_reason,
    video_skip_reason,
)
from app.pipeline.transform import (
    apply as apply_transform,
)
from app.telegram import upload as uploader
from app.telegram.errors import TgError, classify
from app.telegram.pacing import (
    DC_PACER_FLOOR,
    DC_PACER_GROW_SECONDS,
    DC_PACER_SHRINK,
    DC_PACER_START,
    DOWNLOAD_RATE_PER_SLOT,
    MAX_THROTTLE_SLEEP,
    UPLOAD_RATE_PER_SLOT,
    RequestPacer,
    UploadGovernor,
)
from app.telegram.send_ack import message_from_send_response
from app.utils import human_bytes

log = logging.getLogger(__name__)

# 2 GiB for regular accounts, 4 GiB for Premium. A Sender is built with the
# ceiling of its own account (see Account.max_upload_bytes); this is the default.
MAX_UPLOAD_BYTES = REGULAR_UPLOAD_BYTES

# A "post + comment thread" delivery: the thread is paged 100 at a time, starting at
# the comment cursor, and capped so one runaway discussion cannot hold a destination's
# queue for hours. The cap used to be 500 messages read *newest first*, which silently
# dropped the oldest replies of a busy thread -- and re-read the whole 500 on every
# look even when only one new comment had arrived. Reading upward from the cursor makes
# the cap a guard against a runaway thread instead of a hole in the middle of one.
THREAD_PAGE = 100
THREAD_SCAN = 2000
# How quiet a gallery has to be before the thread counts as complete. Comments land two
# to nine minutes after the post, so a thread whose newest reply is already ten minutes
# old when the worker looks (it waits twenty) will not grow again. Skipping the second
# look is not only a saved request: anything it did find would land behind whatever else
# went into the channel in the meantime, away from its own post.
THREAD_SETTLE_SECONDS = 600.0
# Telegram refuses albums with more than ten items.
ALBUM_MAX = 10

# One MTProto stream moves roughly half a megabyte per round trip, which is slow
# on a high-latency link, so big documents are fetched over several streams at
# once. A single stream tops out around 1 MB/s here, so a 20 MB clip already wins.
PARALLEL_DOWNLOAD_BYTES = 8 * 1024 * 1024
# One stream per 16 MB of file, capped: measured ~1.3 MB/s per stream up to 4
# streams, and the host line has far more headroom than that.
DOWNLOAD_STREAM_STEP = 16 * 1024 * 1024
DOWNLOAD_STREAMS = 8
# Telethon silently clamps request_size to 512 KB (its MAX_CHUNK_SIZE), so asking
# for a megabyte does not put a megabyte on the wire: it only switches the iterator
# to the generic one, whose re-fetch around a non-aligned offset earns
# LimitInvalidError from GetFileRequest. Keep this at Telethon's own chunk size.
DOWNLOAD_CHUNK = 512 * 1024
# Telegram only accepts a GetFile limit that is a power-of-two multiple of 4 KB
# (4 KB, 8 KB, ... 512 KB). 48 KB, 96 KB and 200 KB all come back LIMIT_INVALID,
# and Telethon only finds that out after the request has gone out, so every
# request is rounded down here instead of trusting the caller's length.
DOWNLOAD_CHUNK_MIN = 4096
# Chunk requests one stream keeps in flight. Depth 1 spends the whole round trip
# waiting: 512 KB per 570 ms is ~0.9 MB/s per stream, which is exactly what this
# host measured. Deeper queues fill that dead time without opening more sockets.
DOWNLOAD_PIPELINE_DEPTH = 2
# A failed attempt leaves its bytes on disk, and the retry picks them up: a comment
# thread that died at 90% of a 2 GB video used to download it from zero on every
# attempt (157 rows in the live database had moved 446 GB more than they reported).
# The state only makes sense while there is room for it, so a transfer that would
# need more than this fraction of the free space streams without it instead.
RESUME_FREE_FACTOR = 3

# Telegram throttles a non-premium account that opens too many GetFile requests at
# once (FLOOD_PREMIUM_WAIT). One account therefore shares a single gate for chunk
# requests, however many files and streams are running. Four and six measure the
# same (3.4-4.5 MB/s, run to run) and eight is never faster, so prefer the smaller
# number: the same speed with fewer requests waiting on a penalty.
DOWNLOAD_GATE = 4
CHUNK_RETRIES = 5
# A flood is not a broken chunk: the account is simply asking for too much at once,
# and the pacer backs off by itself. Letting five floods abandon the range means a
# busy account loses messages it would have sent an hour later, so floods get their
# own (larger) budget while the connection-error budget stays where it was. Eight,
# not twenty: with the doubling wait in `_flood_backoff` that is two and a half
# minutes of chances, and a file still refused then is better deferred than asked
# again -- on 2026-11-01 two dc5 comment videos collected twenty refusals each in
# about fifty seconds, which is exactly the shape Telegram answers with a longer
# penalty.
FLOOD_CHUNK_RETRIES = 8
# A penalty that keeps coming back for the same file while its neighbours download
# fine is that file's problem, not the account's. One stuck comment attachment used
# to hold every stream of the account back twenty times in a row: the file sat at 3%
# while a 869 MB video next to it crawled. After this many penalties inside the
# window the file waits on its own and the account keeps its pace.
FILE_FLOOD_BUDGET = 3
FILE_FLOOD_WINDOW = 120.0
# A multi-gigabyte transfer can outlive the file reference Telegram handed out when
# the message was read. Renewing it costs one GetMessages; failing the delivery costs
# the whole file, downloaded again from byte zero.
REFERENCE_REFRESHES = 3
REFERENCE_CACHE = 64
# A renewed file reference is only trusted for a bounded time.  Telegram can
# invalidate it sooner; the sender still retries on FILE_REFERENCE_EXPIRED.
REFERENCE_TTL = 300.0
# Same idea for uploads: a 1.6 GB video takes ~25 minutes over one stream.
UPLOAD_STREAMS = 8
# Above this size a file is downloaded and uploaded at the same time instead of
# being parked on disk first: the two directions use separate capacity, so the
# wall time of a big video drops towards max(download, upload) instead of the sum.
PIPELINE_BYTES = 32 * 1024 * 1024
# Part size for the pipelined path; also the download chunk size, so every chunk
# that arrives is exactly one upload part.
PIPELINE_PART = 512 * 1024
# Telegram's own limits: 1024 characters on a media caption, 4096 on a text post.
CAPTION_LIMIT = 1024
TEXT_LIMIT = 4096
# How often a transfer writes a progress line and how often it tells the console.
# Measured over six hours: 2322 of 2694 log lines were progress, one per five
# seconds per transfer. Twenty seconds keeps the same story a quarter as loud.
PROGRESS_LOG_SECONDS = 20.0
PROGRESS_EVENT_SECONDS = 5.0
# A transfer that stops moving would otherwise go silent (the percentage never changes),
# and "silent" is exactly what a stuck download looks like in a log.
PROGRESS_STALL_SECONDS = 120.0


@dataclass(slots=True)
class SendFailure(Exception):
    code: str
    message: str
    retryable: bool = False
    flood_seconds: int = 0
    fatal: bool = False

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.code}: {self.message}"

    @classmethod
    def of(cls, exc: BaseException) -> "SendFailure":
        err: TgError = classify(exc)
        return cls(err.code, err.message, err.retryable, err.flood_seconds, err.fatal)


PHOTO_ERRORS = (PhotoInvalidDimensionsError, PhotoExtInvalidError, PhotoSaveFileInvalidError)

# "Telegram will not accept these particular bytes", as opposed to a network or an
# account problem. Retrying the same album can never succeed — a MultiMedia request
# is refused as a whole because of one item — so the rest of the album goes out
# without the offending item instead of holding the rule's queue for hours.
MEDIA_REFUSED = (
    errors.MediaInvalidError,
    errors.MediaEmptyError,
    errors.PhotoInvalidError,
    errors.VideoFileInvalidError,
    errors.DocumentInvalidError,
    errors.FileEmtpyError,
)


def _photo_rejected(exc: BaseException) -> bool:
    return isinstance(exc, PHOTO_ERRORS)


def _media_refused(exc: BaseException) -> bool:
    return isinstance(exc, MEDIA_REFUSED)


def _peer(channel_id: int, access_hash: int | None):
    return types.InputPeerChannel(channel_id=channel_id, access_hash=access_hash or 0)


def _as_list(result) -> list:
    if result is None:
        return []
    if isinstance(result, (list, tuple)):
        return list(result)
    return [result]


@dataclass(slots=True)
class Footer:
    """The credit line appended to copied/re-uploaded posts."""

    text: str = ""
    url: str = ""
    label: str = ""


def message_link(source, message) -> str:
    """Deep link to one source message, so the credit opens the original post."""
    username = str(getattr(source, "username", "") or "").strip()
    message_id = getattr(message, "id", None)
    if not message_id:
        return f"https://t.me/{username}" if username else ""
    if username:
        return f"https://t.me/{username}/{message_id}"
    # Channels without a username are only reachable through the internal form,
    # which works for members of that channel (the account running the copy is one).
    channel_id = getattr(source, "channel_id", 0) or 0
    if not channel_id:
        return ""
    return f"https://t.me/c/{channel_id}/{message_id}"


def attribution_footer(source, message=None) -> Footer:
    title = str(getattr(source, "title", "") or "").strip()
    username = str(getattr(source, "username", "") or "").strip()
    if not title and not username:
        return Footer()
    label = title or f"@{username}"
    return Footer(f"📎 来源：{label}", message_link(source, message), label)


def _pack_albums(messages: Sequence[types.Message], size: int = ALBUM_MAX) -> list[list[types.Message]]:
    """Cut a comment stream into sendable batches without splitting a source album.

    Comments arrive as albums of up to ten items. Chopping the stream every ten items
    would slice an album in half and deliver two broken halves, so batches follow the
    original grouped_id runs; ungrouped singles are packed in tens.
    """
    batches: list[list[types.Message]] = []
    for _, run in itertools.groupby(messages, key=lambda message: getattr(message, "grouped_id", None)):
        items = list(run)
        batches.extend(items[start : start + size] for start in range(0, len(items), size))
    return batches


def _fit_budget(part: Sequence[types.Message], room: int, *, allow_one: bool) -> tuple[list[types.Message], int]:
    """The longest prefix of a part that fits in `room` bytes, with the bytes it takes.

    A comment batch is an album of up to ten videos, so it can weigh several times the
    per-file cap. Refusing the batch whole either overshoots the post's budget (when
    nothing has gone out yet) or throws away whatever room is left -- a 30 GB cap with
    2 GB videos and 3 GB left would send nothing at all. Filling the part item by item
    spends the allowance down to the last file that fits.

    `allow_one` keeps a single item when the post has spent nothing yet: a cap smaller
    than the post itself should still deliver something rather than nothing.
    """
    kept: list[types.Message] = []
    total = 0
    for message in part:
        size = media_size(message)
        if total + size > room and (kept or not allow_one):
            break
        kept.append(message)
        total += size
    return kept, total


def _media_key(message: types.Message) -> str | None:
    """Identity of the file inside a message, used to spot the same photo twice."""
    photo = getattr(message, "photo", None)
    if photo is not None:
        return f"photo:{photo.id}"
    document = getattr(message, "document", None)
    if document is not None:
        return f"doc:{document.id}"
    return None


def _is_plain(message: types.Message) -> bool:
    return message.media is None or isinstance(message.media, types.MessageMediaWebPage)


def _oversize(message: types.Message, limit: int = MAX_UPLOAD_BYTES) -> bool:
    """True when the file is above the per-file ceiling of the sending account."""
    document = getattr(message, "document", None)
    return bool(document is not None and document.size and document.size > limit)


def _document_name(message: types.Message) -> str:
    """File name carried by a document, if it has one."""
    document = getattr(message, "document", None)
    for attr in getattr(document, "attributes", None) or []:
        if isinstance(attr, types.DocumentAttributeFilename) and attr.file_name:
            return attr.file_name
    return ""


def download_streams_for(size: int, limit: int = DOWNLOAD_STREAMS) -> int:
    """One download stream per 16 MB of file, never more than `limit`."""
    wanted = -(-size // DOWNLOAD_STREAM_STEP)  # ceil division
    return max(1, min(int(limit), wanted))


async def close_iterator(iterator: object) -> None:
    """Hand a download iterator back to Telethon.

    `iter_download` borrows an exported sender for the file's DC and only returns
    it from `close()`. Breaking out of the loop (as a byte-range fetch does) leaves
    the borrow outstanding, so the idle connection is never reclaimed and keeps
    reconnecting whenever Telegram drops it.
    """
    close = getattr(iterator, "close", None) or getattr(iterator, "aclose", None)
    if close is None:
        return
    try:
        await close()
    except Exception:  # releasing a dead iterator must not fail a transfer
        log.debug("closing a download iterator failed", exc_info=True)


def chunk_length(length: int) -> int:
    """Largest GetFile limit Telegram will take that is no bigger than ``length``.

    A caller asks for what is left of a file (a photo tail of 57321 bytes, say);
    Telegram rejects that with LIMIT_INVALID, so the request has to be cut down to
    the biggest power-of-two multiple of 4 KB that fits.
    """
    limit = max(DOWNLOAD_CHUNK_MIN, min(int(length), DOWNLOAD_CHUNK))
    limit -= limit % DOWNLOAD_CHUNK_MIN
    step = DOWNLOAD_CHUNK_MIN
    while step * 2 <= limit:
        step *= 2
    return step


async def fetch_range(client: TelegramClient, message: types.Message, offset: int, length: int) -> bytes:
    """Read exactly ``length`` bytes starting at ``offset``.

    ``upload.getFile`` only accepts 4 KB power-of-two limits and Telethon may
    hand back a full transport chunk even when the caller asked for a short
    tail.  Returning that chunk unchanged used to leak bytes past the requested
    range into WebDAV/RSS callers.  Trim every chunk and keep fetching until the
    exact range is covered; a short/empty reply is an error, never a silent
    truncation.
    """
    if length <= 0:
        return b""
    if offset < 0:
        raise ValueError("range offset must be non-negative")
    requested = int(length)
    # A full-file reader asks for 512 KiB even at the tail.  Telegram
    # legitimately stops at EOF, so clamp to the document size when it is
    # known; a request wholly past EOF is an empty range, not a short read.
    total = int(media_size(message) or 0)
    if total > 0:
        if offset >= total:
            return b""
        length = min(int(length), total - offset)
    # upload.getFile requires an offset and limit aligned to 4 KiB.  A sample
    # verification (file middle/tail) or a WebDAV range can start unaligned;
    # read the enclosing aligned span and return only the requested bytes.
    prefix = int(offset) % DOWNLOAD_CHUNK_MIN
    read_start = int(offset) - prefix
    read_length = int(length) + prefix
    out = bytearray()
    cursor = read_start
    remaining = read_length
    first = True
    while remaining > 0:
        # A GetFile limit must be a 4 KB power-of-two multiple, and Telethon answers
        # an unaligned offset with "An invalid limit was provided" instead of fixing
        # the limit.  Ask for the next power-of-two (up to 512 KiB) so a tail or a
        # photo is normally one request, then trim the returned chunk; shrink until
        # the request divides the offset when the caller starts mid-chunk.
        target = requested + prefix if first else remaining
        size = DOWNLOAD_CHUNK_MIN
        while size < target and size < DOWNLOAD_CHUNK:
            size *= 2
        while size > DOWNLOAD_CHUNK_MIN and cursor % size:
            size //= 2
        iterator = client.iter_download(message, offset=cursor, request_size=size, limit=1)
        chunk = b""
        try:
            async for piece in iterator:
                chunk = piece
                break
        finally:
            await close_iterator(iterator)
        if not isinstance(chunk, (bytes, bytearray)) or not chunk:
            raise OSError(f"Telegram returned a short read at {cursor} ({remaining} bytes remaining)")
        take = min(len(chunk), remaining)
        out.extend(chunk[:take])
        cursor += take
        remaining -= take
        first = False
    return bytes(out[prefix : prefix + int(length)])


class Sender:
    """Executes one delivery group against a destination channel."""

    def __init__(
        self,
        client: TelegramClient,
        temp_dir: Path,
        on_progress=None,
        upload_streams=None,
        download_streams=None,
        download_gate=None,
        download_depth=None,
        stream_transfers=True,
        limiter=None,
        max_upload_bytes=None,
        account_id: int | None = None,
        meter=None,
        pace_history=None,
        ad_filter: bool = True,
    ) -> None:
        # The deployment-wide switch for the advertising filter; a route can still
        # turn it on or off in its own filter_json. Comment threads are filtered too:
        # the linked group is where most of the selling happens.
        self.ad_filter = bool(ad_filter)
        self.client = client
        # The account's history budget, handed in by the runtime. Every read in this
        # class is one request, and a backfill of two hundred posts used to fire them
        # as fast as the worker could loop.
        self.pace_history = pace_history
        self.temp_dir = temp_dir
        # Per-account ceiling: 2 GB normally, 4 GB for a Premium account.
        self.max_upload_bytes = int(max_upload_bytes or MAX_UPLOAD_BYTES)
        self.last_strategy = ""
        # Peers that answered CHAT_FORWARDS_RESTRICTED once. A comment thread's peer
        # is the linked discussion group, and it is often protected even when the
        # channel that hosts the post is not, so every batch used to try forward,
        # then copy, and only then re-upload: measured over eight hours that was 138
        # rejected requests for nothing. Remembering the peer turns it into one probe.
        self._protected_peers: set[int] = set()
        # Renewed messages, keyed by (peer, message id): a file reference goes stale
        # long before a four-gigabyte download finishes.
        # (peer, message, document identity) -> (stored_at, message).  A
        # refreshed message must not be reused for another document/version.
        self._refreshed: dict[tuple, tuple[float, types.Message]] = {}
        self._reference_locks: dict[tuple, asyncio.Lock] = {}
        # Used to space out the albums of a comment thread; the worker does its own
        # acquire for ordinary deliveries before calling send().
        self.limiter = limiter
        self.on_progress = on_progress
        # Albums are downloaded a few files at a time: re-uploading eight large
        # videos one after another is what makes a queue look stuck.
        self.download_concurrency = 3
        self.upload_streams = int(upload_streams or UPLOAD_STREAMS)
        self.download_streams = max(1, int(download_streams or DOWNLOAD_STREAMS))
        # Caps concurrent GetFile requests for the whole account, not per file.
        self.download_gate_size = max(1, int(download_gate or DOWNLOAD_GATE))
        self.download_gate = asyncio.Semaphore(self.download_gate_size)
        # Requests one stream may keep in flight; see DOWNLOAD_PIPELINE_DEPTH.
        self.download_depth = max(1, int(download_depth or DOWNLOAD_PIPELINE_DEPTH))
        # Paces GetFile on top of the gate: the gate caps how many requests exist,
        # the pacer caps how fast they arrive. Only the second one can stop a burst
        # from being read as abuse.
        self.download_pacer = RequestPacer(self.download_gate_size * DOWNLOAD_RATE_PER_SLOT)
        # One pacer per datacenter. Telegram meters GetFile per DC as well as per
        # account: measured from this host DC4 answers a burst with 25 second waits
        # while DC1 and DC5 stream at 20 MB/s on the same account, so a single
        # account-wide rate let one slow DC's back-off hold every fast file back.
        # Each DC now learns its own ceiling, and only the account pacer is shared.
        self._dc_pacers: dict[int, RequestPacer] = {}
        # SaveFilePart needs the same treatment for the same reason: eight streams
        # that each sleep out their own penalty wake up together and collect a new
        # one, which is how a 1 GB upload absorbed 328 FLOOD_PREMIUM_WAITs and never
        # passed 1.4 MB/s. The governor holds the whole account back at once.
        self.upload_governor = UploadGovernor(self.upload_streams * UPLOAD_RATE_PER_SLOT)
        # How many SaveBigFilePart requests may exist at once for the whole account.
        # Each file opens up to `upload_streams` uploaders, so four threads streaming
        # four videos used to ask Telegram to store sixty-four parts simultaneously
        # and every one of them slowed down; the gate keeps the account at one file's
        # worth of concurrency however many files are in flight.
        self.upload_gate = asyncio.Semaphore(self.upload_streams)
        # Big documents are piped straight from the download to the upload instead
        # of being written to disk first; switch off to fall back to the old path.
        self.stream_transfers = bool(stream_transfers)
        # One back-off clock for the whole account: when Telegram tells one chunk
        # to wait, every other chunk waits too. Retrying from eight streams at once
        # is what turns a 3 second penalty into a 10 second one.
        self._throttle_until = 0.0
        # How many files are downloading right now. The gate is split between them,
        # so five threads streaming five videos open three streams each instead of
        # queueing eighty requests behind sixteen slots.
        self._active_files = 0
        # Penalties per file, so one un-downloadable attachment cannot slow the rest.
        self._file_floods: dict[int, list[float]] = {}
        # Penalties per datacenter, keyed by the files that collected them: two files
        # of the same DC being refused within the window is the DC's budget talking,
        # and then no single file may be singled out for it.
        self._dc_penalised: dict[int, dict[int, float]] = {}
        # Byte accounting: the meter groups what this account moves by rule and hour.
        self.account_id = int(account_id or 0)
        self.meter = meter

    def apply_profile(
        self,
        upload_streams: int,
        download_streams: int,
        download_gate: int,
        download_depth: int | None = None,
    ) -> None:
        """Adopt a new transfer budget, e.g. when an account turns out to be Premium.

        The old gate is left to whoever is holding it: those chunks finish and
        release into an object nobody waits on any more, while every new chunk
        queues on the fresh one.
        """
        self.upload_streams = max(1, int(upload_streams))
        self.download_streams = max(1, int(download_streams))
        self.download_gate_size = max(1, int(download_gate))
        self.download_gate = asyncio.Semaphore(self.download_gate_size)
        self.download_pacer = RequestPacer(self.download_gate_size * DOWNLOAD_RATE_PER_SLOT)
        # A new budget means new ceilings: let every DC relearn its own rate.
        self._dc_pacers = {}
        self.upload_governor = UploadGovernor(self.upload_streams * UPLOAD_RATE_PER_SLOT)
        self.upload_gate = asyncio.Semaphore(self.upload_streams)
        if download_depth is not None:
            self.download_depth = max(1, int(download_depth))

    def _enter_file(self) -> None:
        self._active_files += 1

    def _leave_file(self) -> None:
        self._active_files = max(0, self._active_files - 1)

    @staticmethod
    def _dc_of(message: types.Message) -> int:
        """The datacenter that holds this file, or 0 when Telegram did not say."""
        document = getattr(message, "document", None)
        if document is not None:
            return int(getattr(document, "dc_id", 0) or 0)
        photo = getattr(message, "photo", None)
        return int(getattr(photo, "dc_id", 0) or 0)

    def _pacer_for(self, dc_id: int) -> RequestPacer:
        """The pacer of one datacenter, created on first use."""
        pacer = self._dc_pacers.get(dc_id)
        if pacer is None:
            ceiling = self.download_gate_size * DOWNLOAD_RATE_PER_SLOT
            pacer = RequestPacer(
                ceiling,
                # A small account's whole ceiling can be 8 req/s; never set the floor
                # above it, or the pacer has no room to back off at all.
                min(DC_PACER_FLOOR, ceiling / 2),
                label=f"download dc{dc_id or '?'}",
                shrink=DC_PACER_SHRINK,
                grow_seconds=DC_PACER_GROW_SECONDS,
                start=DC_PACER_START,
            )
            self._dc_pacers[dc_id] = pacer
        return pacer

    def _stream_budget(self, size: int) -> int:
        """How many download streams this file may open given the account's gate."""
        share = max(1, self.download_gate_size // max(1, self._active_files))
        return max(1, min(download_streams_for(size, self.download_streams), share))

    def _progress(self, label: str):
        """Two cadences: a quiet log line and a responsive dashboard event.

        The line is for reading a transfer back later; the event drives the progress
        card. They used to share one five-second clock, which made every transfer
        print about twenty lines -- 86% of the whole log was progress and the parts
        worth grepping for were buried in it. The event keeps its five seconds so the
        console still moves; the line only speaks every twenty.
        """
        state = {"log_at": 0.0, "event_at": 0.0, "log_pct": -1, "event_pct": -1}

        def callback(current: int, total: int) -> None:
            total = int(total or 0)
            pct = int(current * 100 / total) if total else 0
            now_ts = time.monotonic()
            since = now_ts - state["log_at"]
            size = human_bytes(total) if total else "?"
            if pct != state["log_pct"] and (pct >= 100 or since >= PROGRESS_LOG_SECONDS):
                state["log_at"] = now_ts
                state["log_pct"] = pct
                log.info("%s: %s%% of %s", label, pct, size)
            elif since >= PROGRESS_STALL_SECONDS:
                # Same percentage for two minutes: say so, once every two minutes.
                state["log_at"] = now_ts
                log.info("%s: still %s%% of %s", label, pct, size)
            if pct != state["event_pct"] and (pct >= 100 or now_ts - state["event_at"] >= PROGRESS_EVENT_SECONDS):
                state["event_at"] = now_ts
                state["event_pct"] = pct
                if self.on_progress is not None:
                    try:
                        self.on_progress(label, pct, int(current or 0), total)
                    except Exception:  # progress must never break a transfer
                        log.debug("progress callback failed", exc_info=True)

        return callback

    async def send(
        self,
        *,
        mode: str,
        auto_reupload: bool,
        transform_json: dict | None,
        source,
        destination,
        messages: Sequence[types.Message],
        attribution: bool = False,
        peer=None,
    ) -> list[int]:
        if not messages:
            raise SendFailure("EMPTY", "nothing to send", fatal=True)
        transform = Transform.from_json(transform_json)
        # Forwarded posts already carry the source header; only copied or re-uploaded
        # content needs the credit line, so it is attached per message below (every post
        # links to its own original, not just to the channel).
        credited = source if attribution else None
        # Comment threads live in the linked group, so forwarding has to name that peer
        # instead of the source channel.
        src = peer if peer is not None else _peer(source.channel_id, source.access_hash)
        dst = _peer(destination.channel_id, destination.access_hash)

        has_media = any(not _is_plain(message) for message in messages)
        # The peer, not the source row, is what Telegram judges: a post from an open
        # channel is still refused when its comments live in a protected group.
        peer_id = int(getattr(src, "channel_id", 0) or 0)
        protected = bool(getattr(source, "noforwards", False)) or peer_id in self._protected_peers
        if mode == "forward":
            if protected:
                # Telegram refuses both forwarding and file-reference reuse out of protected
                # channels, so media has to be re-uploaded; plain text still copies for free.
                order = ["reupload"] if (has_media and auto_reupload) else ["copy"]
            elif transform.prefix or transform.suffix:
                # A forward carries the original text and nothing else, so a caption this
                # route writes would be dropped without a word. A copy reuses the file
                # reference in place -- no byte moves -- and carries the caption.
                order = ["copy"] if self._adds_caption(transform, source, messages) else ["forward", "copy"]
            else:
                order = ["forward", "copy"]
        else:
            order = [mode]
        if mode in ("forward", "copy") and auto_reupload and "reupload" not in order:
            order.append("reupload")

        last: SendFailure | None = None
        for strategy in order:
            try:
                if strategy == "forward":
                    # Forwarding keeps the original text, so only the silent flag survives.
                    ids = await self._forward(src, dst, messages, Transform(silent=transform.silent))
                elif strategy == "copy":
                    ids = await self._copy(dst, messages, transform, credited)
                else:
                    ids = await self._reupload(dst, messages, transform, credited)
                self.last_strategy = strategy
                return ids
            except SendFailure as failure:
                last = failure
                if failure.code == "CHAT_FORWARDS_RESTRICTED" and peer_id and peer_id not in self._protected_peers:
                    self._protected_peers.add(peer_id)
                    log.info("peer %s refuses forwards; remembering it for this account", peer_id)
                downgradable = failure.code in {
                    "CHAT_FORWARDS_RESTRICTED",
                    "MEDIA_EMPTY",
                    "CHAT_WRITE_FORBIDDEN",
                    "RPC_ERROR",
                }
                if failure.fatal and failure.code not in {"CHAT_FORWARDS_RESTRICTED", "MEDIA_EMPTY"}:
                    raise
                if not downgradable or strategy == order[-1]:
                    if failure.code == "CHAT_FORWARDS_RESTRICTED" and "reupload" not in order:
                        # Every retry would hit the same wall: the channel forbids forwarding
                        # and this rule may not re-upload. Report it once, as a decision,
                        # instead of spending ten attempts to learn nothing.
                        raise SendFailure(
                            "PROTECTED",
                            "该频道禁止转发，且这条规则没有开启「重新上传」",
                            fatal=True,
                        ) from failure
                    raise
                log.info("strategy %s failed (%s); falling back", strategy, failure.code)
        raise last or SendFailure("UNKNOWN", "delivery failed", fatal=True)

    async def send_thread(
        self,
        *,
        mode: str,
        auto_reupload: bool,
        transform_json: dict | None,
        source,
        destination,
        thread: dict,
        filter_json: dict | None = None,
        attribution: bool = False,
        on_chunk=None,
    ) -> list[int]:
        """Send one post together with the media sitting in its comment thread.

        The channel often only carries a teaser album while the linked group holds the
        full gallery. Everything is sent in source order — the post first, then the
        comments oldest-first — and the next post waits until this one is done. What has
        gone out is recorded through on_chunk (the post as a flag, the comments as the
        last id sent) so a retry or a second look resumes instead of posting the whole
        thread again, and so comments that arrive later are still picked up.
        """
        root_id = int(thread.get("root") or 0)
        # Whether this post costs us bytes: a forward of a source that refuses
        # forwarding still has to be re-uploaded, and only then does the size cap
        # describe a bill instead of a taste.
        mirrors = mirrors_media(mode, bool(getattr(source, "noforwards", False)))
        album_ids = [int(value) for value in (thread.get("album") or [root_id]) if value]
        done = int(thread.get("done") or 0)
        # Progress is "the post went out" plus "the last comment id that went out",
        # not a count of batches. The comment list keeps growing, so a batch boundary
        # moves under a counter: 25 comments went out as 3 batches of 10, five more
        # arrive, and batch 4 now holds ids 20-29 -- the five that already went out.
        # Counting batches would then silently drop 25-29. Rows written before this
        # cursor existed only carry the old counter, so they keep counting until they
        # drain and every new row uses ids.
        posted = bool(thread.get("posted"))
        raw_upto = thread.get("upto")
        cursor = raw_upto is not None or "posted" in thread
        upto = int(raw_upto or 0)
        src = _peer(source.channel_id, source.access_hash)
        dst = _peer(destination.channel_id, destination.access_hash)

        album = await self._album_messages(src, album_ids)
        # The route may have gained a filter or an advert rule after this row was
        # queued, so the post is measured again here rather than trusting the ids
        # recorded at enqueue time.
        root = next((message for message in album if message.id == root_id), album[0] if album else None)
        if root is not None:
            text_reason = text_filter_reason(root, filter_json)
            if text_reason:
                raise SendFailure("FILTERED", text_reason, fatal=True)
            if self.ad_filter and spam.enabled(filter_json, default=True):
                verdict = spam.classify(
                    getattr(root, "message", "") or "",
                    entities=getattr(root, "entities", None) or [],
                    kind=media_kind(root),
                    off=spam.off_rules(filter_json),
                    allow=spam.allow_domains(filter_json),
                )
                if verdict.blocked_at(spam.threshold(filter_json)):
                    raise SendFailure("FILTERED", f"AD: {verdict.label}", fatal=True)
        reason = post_video_reason(album, filter_json)
        if reason:
            # The post is one unit: its caption sits on the cover photo, so sending the
            # rest of the album would publish the text of a film that never arrives. The
            # comments live in the linked group and are their own post, so they go out.
            log.info(
                "thread %s: the post is below the video floor (%s); only its comments go out",
                root_id,
                reason,
            )
            album = []
        else:
            album = [
                message
                for message in album
                if item_filter_reason(message, filter_json, mirrors=mirrors) is None
            ]
        chat, comments = await self._thread_comments(src, root_id, album, min_id=upto if cursor else 0)
        if thread is not None:
            # Has the gallery stopped growing? A thread whose newest reply is already
            # older than THREAD_SETTLE_SECONDS is complete, so the worker skips the
            # second look instead of appending late comments behind a younger post.
            stamps = [getattr(message, "date", None) for message in comments]
            newest = max((stamp for stamp in stamps if stamp is not None), default=None)
            if newest is None:
                # Twenty minutes after the post and the thread holds nothing at all:
                # there is no gallery left to grow, so the second look has nothing to
                # find and would only cost a read.
                thread["settled"] = True
            else:
                if newest.tzinfo is None:
                    newest = newest.replace(tzinfo=timezone.utc)
                quiet = (datetime.now(timezone.utc) - newest).total_seconds()
                thread["settled"] = quiet > THREAD_SETTLE_SECONDS

        # Comment threads are mostly spam: only media is forwarded, bare text and
        # link previews are dropped. Videos below the route's floor go the same way.
        media_comments: list[types.Message] = []
        skipped_videos = 0
        skipped_caps = 0
        skipped_ads = 0
        ads_on = self.ad_filter and spam.enabled(filter_json, default=True)
        ad_threshold = spam.threshold(filter_json)
        for message in comments:
            if _is_plain(message):
                continue
            if blocked_reason(message, filter_json):
                skipped_ads += 1
                continue
            if ads_on and spam.classify(
                getattr(message, "message", "") or "",
                entities=getattr(message, "entities", None) or [],
                kind=media_kind(message),
                off=spam.off_rules(filter_json),
                allow=spam.allow_domains(filter_json),
            ).blocked_at(ad_threshold):
                # A comment thread is an album of pictures with a sales pitch stapled
                # to it; the picture alone looks like content, so the caption decides.
                skipped_ads += 1
                continue
            if video_skip_reason(message, filter_json, mirrors=mirrors):
                # "too small" and "too big" are opposite verdicts; a single counter would
                # hide which one is doing the work when someone tunes the rule.
                if video_cap_reason(message, filter_json):
                    skipped_caps += 1
                else:
                    skipped_videos += 1
                continue
            media_comments.append(message)
        if skipped_videos or skipped_caps or skipped_ads:
            log.info(
                "thread %s: %s comment video(s) below the quality floor, %s above the size cap "
                "and %s advertising comment(s) were skipped",
                root_id,
                skipped_videos,
                skipped_caps,
                skipped_ads,
            )
        if cursor:
            media_comments = [message for message in media_comments if message.id > upto]
        plan: list[tuple[object, list[types.Message], bool]] = []
        if album and not (cursor and posted):
            plan.append((src, album, True))
        if media_comments:
            peer = chat if chat is not None else src
            plan.extend((peer, batch, False) for batch in _pack_albums(media_comments))
        if not plan:
            if reason and not posted:
                raise SendFailure("FILTERED", reason, fatal=True)
            raise SendFailure("EMPTY", "nothing to send", fatal=True)
        log.info(
            "thread %s: %s post item(s) + %s media comment(s) (%s text or low-quality video dropped) -> %s album(s) to %s",
            root_id,
            len(album),
            len(media_comments),
            len(comments) - len(media_comments),
            len(plan),
            getattr(destination, "title", dst.channel_id),
        )

        # A post's comment section can hold hundreds of gigabytes -- one 219-comment
        # thread carried 226 GB -- so a rule may cap how much it mirrors per post. Only
        # bytes that cross the wire count, which is why the counter follows the strategy
        # that actually ran: a forwarded part costs nothing.
        budget = int((filter_json or {}).get("max_thread_bytes") or 0)
        # The budget follows the post across retries: the caller keeps this counter in
        # thread_json, so a flood wait cannot hand the same post a second allowance.
        spent = int((thread or {}).get("bytes") or 0)
        over_budget = False
        sent: list[int] = []
        strategies: list[str] = []
        skipped = 0
        capped = 0
        for index, (peer, batch, is_post) in enumerate(plan):
            if not cursor and index < done:
                continue
            if budget and spent >= budget:
                # The parts left out are a decision, not a failure: advance the cursor so
                # a later look does not send them behind our back.
                over_budget = True
                capped += len(batch)
                if on_chunk is not None:
                    await on_chunk(index + 1, batch, is_post, [])
                continue
            # A comment batch is usually an album, but it can also hold plain replies
            # (or a bare link preview). Albums cannot carry those, so the media goes out
            # as one album and every text reply follows on its own.
            media = [message for message in batch if not _is_plain(message)]
            texts = [message for message in batch if _is_plain(message) and (message.message or "").strip()]
            peer_id = int(getattr(peer, "channel_id", 0) or 0)
            # What this batch put in the destination. The caller records these ids as they
            # arrive: a thread that is interrupted (deploy, restart, watchdog) resumes from
            # its cursor and never re-sends them, so a ledger written only at the end of
            # the thread would lose every id the earlier passes had already delivered.
            part_ids: list[int] = []
            for part in ([media] if media else []) + [[message] for message in texts]:
                cost = sum(media_size(message) for message in part)
                # A plain forward costs no bytes at all, so a byte cap must not slice an
                # album before Telegram has been given the chance to refuse the forward.
                # Once the thread has spent something -- or the source is known to forbid
                # forwarding -- the cap is real and the part is filled item by item.
                chargeable = (
                    spent > 0
                    or mode != "forward"
                    or bool(getattr(source, "noforwards", False))
                    or peer_id in self._protected_peers
                )
                if budget and chargeable and spent + cost > budget:
                    # Never *start* a part that would push the post past its cap -- the
                    # counter only moves after a send, so a ten-gigabyte album would
                    # overshoot a 30 GB budget by that much. But refusing the batch whole
                    # also throws away the room that is left (3 GB free and 2 GB videos
                    # used to send nothing), so the part is filled item by item instead.
                    original = len(part)
                    part, cost = _fit_budget(part, budget - spent, allow_one=spent == 0)
                    if not part:
                        over_budget = True
                        capped += original
                        continue
                    if len(part) < original:
                        over_budget = True
                        capped += original - len(part)
                if self.limiter is not None:
                    await self.limiter.acquire(destination.channel_id)
                delivered = await self._send_part(
                    part=part,
                    mode=mode,
                    auto_reupload=auto_reupload,
                    transform_json=transform_json,
                    source=source,
                    destination=destination,
                    # Only the post carries text; crediting every comment album would
                    # bury the gallery under identical captions.
                    attribution=attribution and is_post,
                    peer=peer,
                    root_id=root_id,
                )
                if delivered is None:
                    skipped += 1
                    continue
                sent.extend(delivered)
                part_ids.extend(delivered)
                strategies.append(self.last_strategy)
                if self.last_strategy == "reupload":
                    spent += cost
                    if thread is not None:
                        thread["bytes"] = spent
            if on_chunk is not None:
                await on_chunk(index + 1, batch, is_post, part_ids)
        if over_budget:
            log.info(
                "thread %s: stopped after %.1f GB of media (the rule caps a post at %.1f GB; %s item(s) left out)",
                root_id,
                spent / 1024**3,
                budget / 1024**3,
                capped,
            )
        if over_budget and not sent:
            # The budget was already spent when this pass started, so nothing could go
            # out. Calling that "sent" would hide a decision behind a delivery that never
            # happened -- and on a resumed post it would also schedule a second look that
            # can only hit the cap again.
            raise SendFailure("FILTERED", f"单帖流量上限 {budget / 1024**3:.1f} GB", fatal=True)
        if not sent and skipped:
            # Everything was over the upload limit: report it instead of pretending
            # the post went out.
            raise SendFailure("TOO_BIG", "every file of this post is above the 2 GB upload limit", fatal=True)
        if strategies:
            self.last_strategy = strategies[0] if len(set(strategies)) == 1 else "mixed"
        return sent

    async def _send_part(
        self,
        *,
        part: list[types.Message],
        mode: str,
        auto_reupload: bool,
        transform_json: dict | None,
        source,
        destination,
        attribution: bool,
        peer,
        root_id: int,
    ) -> list[int] | None:
        """Send one chunk of a thread, dropping files Telegram refuses to take.

        A file above the 2 GB limit cannot be uploaded by a non-premium account. Failing
        the whole post over one such video would also lose the rest of the gallery, so the
        offenders are removed and the remainder is retried once. Returns None when there
        was nothing left to send.
        """
        try:
            return await self.send(
                mode=mode,
                auto_reupload=auto_reupload,
                transform_json=transform_json,
                source=source,
                destination=destination,
                messages=part,
                attribution=attribution,
                peer=peer,
            )
        except SendFailure as failure:
            if failure.code != "TOO_BIG":
                raise
            trimmed = [message for message in part if not _oversize(message, self.max_upload_bytes)]
            if len(trimmed) == len(part):
                raise
            log.warning(
                "thread %s: %s file(s) are above the 2 GB upload limit and were skipped",
                root_id,
                len(part) - len(trimmed),
            )
            if not trimmed:
                return None
            return await self.send(
                mode=mode,
                auto_reupload=auto_reupload,
                transform_json=transform_json,
                source=source,
                destination=destination,
                messages=trimmed,
                attribution=attribution,
                peer=peer,
            )

    async def _history(self) -> None:
        """Take a slot of the account's history budget before a history read.

        The pacer only spaces the requests out; it does not hold the worker behind a
        flood window, so a delivery never waits for the catch-up path to recover.
        """
        if self.pace_history is not None:
            await self.pace_history()

    async def _album_messages(self, src, ids: Sequence[int]) -> list[types.Message]:
        """The post's own messages (an album, or a single message)."""
        ids = [value for value in ids if value]
        if not ids:
            return []
        try:
            await self._history()
            found = await self.client.get_messages(src, ids=ids)
        except Exception as exc:  # mapped to a domain error
            raise SendFailure.of(exc) from exc
        messages = [message for message in _as_list(found) if message is not None]
        messages.sort(key=lambda message: message.id)
        return messages

    async def _thread_comments(
        self, src, root_id: int, album: Sequence[types.Message], *, min_id: int = 0
    ):
        """Resolve the discussion group and read the comments, oldest first.

        min_id is the comment cursor of a resumed thread: everything at or below it
        has already been sent (or deliberately skipped), so only newer replies are
        worth a request.
        """
        try:
            await self._history()
            discussion = await self.client(
                functions.messages.GetDiscussionMessageRequest(peer=src, msg_id=root_id)
            )
        except errors.MsgIdInvalidError:
            return None, []
        except Exception as exc:  # mapped to a domain error
            raise SendFailure.of(exc) from exc
        chat = next(
            (item for item in (getattr(discussion, "chats", None) or []) if isinstance(item, types.Channel)),
            None,
        )
        if chat is None:
            return None, []
        replies = await self._replies(src, root_id, min_id=min_id)
        # Hand forward_messages an explicit input peer: the entity returned by
        # GetDiscussionMessage is not necessarily in Telethon's session cache.
        chat = _peer(chat.id, getattr(chat, "access_hash", None))
        # The channel's teaser album is normally part of the thread as well; keep one copy.
        seen = {key for key in (_media_key(message) for message in album) if key}
        unique: list[types.Message] = []
        for message in replies:
            key = _media_key(message)
            if key is not None:
                if key in seen:
                    continue
                seen.add(key)
            unique.append(message)
        return chat, unique

    async def _replies(self, src, root_id: int, *, min_id: int = 0) -> list[types.Message]:
        """Page through messages.getReplies and return them in chronological order.

        The API hands replies back newest first, so offset_id walks backwards while
        min_id tells the server where the cursor is: with a cursor the walk stops as
        soon as it reaches the last comment that went out, instead of reading the
        whole window again on every look.
        """
        out: list[types.Message] = []
        offset = 0
        while len(out) < THREAD_SCAN:
            try:
                await self._history()
                page = await self.client(
                    functions.messages.GetRepliesRequest(
                        peer=src,
                        msg_id=root_id,
                        offset_id=offset,
                        offset_date=None,
                        add_offset=0,
                        limit=min(THREAD_PAGE, THREAD_SCAN - len(out)),
                        max_id=0,
                        min_id=int(min_id),
                        hash=0,
                    )
                )
            except errors.MsgIdInvalidError:
                return []
            except Exception as exc:  # mapped to a domain error
                raise SendFailure.of(exc) from exc
            batch = [message for message in (getattr(page, "messages", None) or []) if message is not None]
            if not batch:
                break
            out.extend(batch)
            offset = batch[-1].id
            if len(batch) < THREAD_PAGE:
                break
        out.sort(key=lambda message: message.id)
        return [message for message in out if getattr(message, "action", None) is None]
    async def _forward(self, src, dst, messages, transform: Transform) -> list[int]:
        ids = [m.id for m in messages]
        try:
            result = await self.client.forward_messages(
                dst,
                ids,
                from_peer=src,
                silent=transform.silent,
            )
        except Exception as exc:  # mapped to a domain error
            raise SendFailure.of(exc) from exc
        return [m.id for m in _as_list(result)]

    def _adds_caption(self, transform: Transform, source, messages: Sequence[types.Message]) -> bool:
        """Whether this rule's template has anything to say about this post.

        A photo post has no video, so a "{size} · {duration}" line renders to nothing and
        the emptied line is dropped; forwarding it is free and keeps the source header, so
        there is nothing to gain by copying it.
        """
        for message in messages:
            rendered = self._render(transform, source, message, post=messages)
            if rendered.prefix or rendered.suffix:
                return True
        return False

    def _render(self, transform: Transform, source, message, post=None) -> Transform:
        """Expand {source}, {date}, {size} … in the prefix and suffix.

        `post` is the whole album the message belongs to: {size} and {duration} describe
        the film of the post, which is often the item *after* the one carrying the caption.
        """
        if not (transform.prefix or transform.suffix):
            return transform
        title = getattr(source, "title", "") or ""
        username = getattr(source, "username", "") or ""
        return replace(
            transform,
            prefix=render_template(
                transform.prefix, source_title=title, source_username=username, message=message, post=post
            ),
            suffix=render_template(
                transform.suffix, source_title=title, source_username=username, message=message, post=post
            ),
        )

    def _fit(self, message, text: str | None, entities) -> tuple[str, list]:
        """Cut a caption down to Telegram's limit instead of failing the delivery."""
        limit = TEXT_LIMIT if _is_plain(message) else CAPTION_LIMIT
        fitted, fitted_entities = clamp_text(text or "", entities, limit)
        if len(fitted) != len(text or ""):
            log.warning(
                "caption of message %s is %d characters; trimmed to %d",
                getattr(message, "id", "?"),
                utf16_len(text or ""),
                utf16_len(fitted),
            )
        return fitted, fitted_entities

    def _credit(self, transform: Transform, source, message) -> Transform:
        """Attach this message's own credit line, linking to the original post."""
        transform = self._render(transform, source, message)
        if source is None:
            return transform
        footer = attribution_footer(source, message)
        if not footer.text:
            return transform
        # Telegram rejects captions over 1024 characters; a long post would lose the
        # whole delivery over a credit line, so the credit is dropped instead.
        limit = 4096 if _is_plain(message) else 1024
        if utf16_len(message.message or "") + utf16_len(footer.text) + 2 > limit:
            log.warning("caption of message %s is too long for a credit line; skipping it", message.id)
            return transform
        return replace(transform, footer=footer.text, footer_url=footer.url, footer_link=footer.label)

    def _album_credit(self, messages: Sequence[types.Message], transform: Transform, source) -> list[Transform]:
        """Give an album a single credit line, on the item that already carries the text.

        Telegram renders one caption block per album, so stamping the credit on every
        item made photo-only items look like the whole post and hid the real caption.
        Source channels put the text on one item and leave the rest empty; this mirrors
        that.  Texts themselves are never dropped: each item keeps its own caption.
        """
        transforms = [self._render(transform, source, message, post=messages) for message in messages]
        if source is None:
            return transforms
        carrier = next((index for index, m in enumerate(messages) if (m.message or "").strip()), 0)
        message = messages[carrier]
        footer = attribution_footer(source, message)
        if not footer.text:
            return transforms
        limit = 4096 if _is_plain(message) else 1024
        if utf16_len(message.message or "") + utf16_len(footer.text) + 2 > limit:
            log.warning("caption of message %s is too long for a credit line; skipping it", message.id)
            return transforms
        # The carrier keeps the transform it was rendered with: starting from the raw one
        # would put "📦 {size}" in the caption verbatim.
        transforms[carrier] = replace(
            transforms[carrier], footer=footer.text, footer_url=footer.url, footer_link=footer.label
        )
        return transforms

    async def _copy(self, dst, messages, transform: Transform, source=None) -> list[int]:
        try:
            if len(messages) == 1:
                message = messages[0]
                text, entities = self._fit(
                    message,
                    *apply_transform(message.message, message.entities, self._credit(transform, source, message)),
                )
                if _is_plain(message):
                    sent = await self.client.send_message(
                        dst,
                        text or "",
                        formatting_entities=entities,
                        link_preview=bool(getattr(message, "web_preview", None)),
                        silent=transform.silent,
                    )
                else:
                    sent = await self.client.send_file(
                        dst,
                        message.media,
                        caption=text or "",
                        formatting_entities=entities,
                        silent=transform.silent,
                    )
                return [sent.id]

            files, captions, entities = [], [], []
            album = [message for message in messages if not _is_plain(message)]
            for message, item_transform in zip(album, self._album_credit(album, transform, source), strict=True):
                text, ents = self._fit(message, *apply_transform(message.message, message.entities, item_transform))
                files.append(message.media)
                captions.append(text or "")
                entities.append(ents)
            if not files:
                raise SendFailure("MEDIA_EMPTY", "album had no media", fatal=True)
            if len(files) == 1:
                sent = await self.client.send_file(
                    dst, files[0], caption=captions[0], formatting_entities=entities[0], silent=transform.silent
                )
                return [sent.id]
            result = await self.client.send_file(
                dst,
                files,
                caption=captions,
                formatting_entities=entities,
                silent=transform.silent,
            )
            return [m.id for m in _as_list(result)]
        except SendFailure:
            raise
        except Exception as exc:
            raise SendFailure.of(exc) from exc

    async def _reupload(self, dst, messages, transform: Transform, source=None) -> list[int]:
        paths: list[str] = []
        failed = False
        try:
            if len(messages) == 1:
                message = messages[0]
                text, entities = self._fit(
                    message,
                    *apply_transform(message.message, message.entities, self._credit(transform, source, message)),
                )
                if _is_plain(message):
                    sent = await self.client.send_message(
                        dst,
                        text or "",
                        formatting_entities=entities,
                        link_preview=bool(getattr(message, "web_preview", None)),
                        silent=transform.silent,
                    )
                    return [sent.id]
                if self._streamable(message):
                    handle = await self._stream_upload(message)
                    sent = await self._send_path(
                        dst,
                        handle,
                        message=message,
                        caption=text or "",
                        entities=entities,
                        silent=transform.silent,
                    )
                    return [sent.id]
                path = await self._download(message)
                paths.append(path)
                sent = await self._send_path(
                    dst,
                    path,
                    message=message,
                    caption=text or "",
                    entities=entities,
                    silent=transform.silent,
                )
                return [sent.id]

            media_messages = [message for message in messages if not _is_plain(message)]
            captions, entities, kwargs = [], [], []
            credits = self._album_credit(media_messages, transform, source)
            for message, item_transform in zip(media_messages, credits, strict=True):
                text, ents = self._fit(message, *apply_transform(message.message, message.entities, item_transform))
                captions.append(text or "")
                entities.append(ents)
                kwargs.append(self._media_kwargs(message))
            # Big documents are piped to the server while the small items download in
            # parallel: an album holding a 1 GB video no longer costs a full download
            # followed by a full upload.
            files: list = [None] * len(media_messages)
            big = [index for index, message in enumerate(media_messages) if self._streamable(message)]
            small = [index for index in range(len(media_messages)) if index not in big]
            staged = (
                asyncio.create_task(self._download_album([media_messages[index] for index in small]))
                if small
                else None
            )
            try:
                for index in big:
                    try:
                        handle = await self._stream_upload(media_messages[index])
                    except SendFailure as failure:
                        if failure.code != "FILE_STUCK":
                            raise
                        log.warning(
                            "album item %s will not download (%s), sending the rest without it",
                            media_messages[index].id,
                            failure.message,
                        )
                        continue
                    files[index] = await self._materialise(dst, handle, media_messages[index], kwargs[index])
                downloaded = await staged if staged is not None else []
            except BaseException:
                if staged is not None:
                    staged.cancel()
                    await asyncio.gather(staged, return_exceptions=True)
                raise
            paths.extend(item for item in downloaded if item)
            for index, path in zip(small, downloaded, strict=True):
                if not path:
                    continue
                message = media_messages[index]
                if getattr(message, "document", None) is not None:
                    # send_file(list) cannot carry a per-item cover, so documents are
                    # uploaded (with their thumbnail) before the album is assembled.
                    files[index] = await self._preupload_document(dst, path, message, kwargs[index])
                else:
                    files[index] = path
            keep = [index for index, item in enumerate(files) if item is not None]
            if not keep:
                raise SendFailure("MEDIA_EMPTY", "album had no media", fatal=True)
            if len(keep) != len(files):
                # A dropped item shifts everything after it: keep the captions and the
                # entities lined up with the files that actually made it.
                files = [files[index] for index in keep]
                captions = [captions[index] for index in keep]
                entities = [entities[index] for index in keep]
                media_messages = [media_messages[index] for index in keep]
            if len(media_messages) == 1:
                if isinstance(files[0], str):
                    sent = await self._send_path(
                        dst,
                        files[0],
                        message=media_messages[0],
                        caption=captions[0],
                        entities=entities[0],
                        silent=transform.silent,
                    )
                else:
                    sent = await self.client.send_file(
                        dst,
                        files[0],
                        caption=captions[0],
                        formatting_entities=entities[0],
                        silent=transform.silent,
                    )
                return [sent.id]
            try:
                result = await self.client.send_file(
                    dst,
                    files,
                    caption=captions,
                    formatting_entities=entities,
                    silent=transform.silent,
                    # Documents were pre-uploaded above; only photos are still paths here.
                    force_document=False,
                )
            except Exception as exc:
                if _media_refused(exc):
                    # One bad item poisons the whole album: Telegram refuses the
                    # MultiMedia request and nothing at all is sent, so the delivery
                    # could never finish. Send what is sendable, drop the rest.
                    log.warning(
                        "album rejected (%s); sending its %s item(s) one by one",
                        type(exc).__name__,
                        len(files),
                    )
                    result = []
                    for index, item in enumerate(files):
                        try:
                            sent = await self.client.send_file(
                                dst,
                                [item],
                                caption=captions[index],
                                formatting_entities=entities[index],
                                silent=transform.silent,
                                force_document=False,
                            )
                        except Exception as item_exc:
                            if not _media_refused(item_exc):
                                raise
                            log.warning(
                                "album item %s will not upload (%s), sending the rest without it",
                                getattr(media_messages[index], "id", "?"),
                                type(item_exc).__name__,
                            )
                            continue
                        result.extend(_as_list(sent))
                    if not result:
                        raise SendFailure("MEDIA_EMPTY", "no item of this album could be sent", fatal=True) from exc
                elif any(getattr(m, "photo", None) is not None for m in messages) and _photo_rejected(exc):
                    log.info("album of photos rejected (%s); sending as documents", type(exc).__name__)
                    result = await self.client.send_file(
                        dst,
                        files,
                        caption=captions,
                        formatting_entities=entities,
                        silent=transform.silent,
                        force_document=True,
                    )
                else:
                    raise
            return [m.id for m in _as_list(result)]
        except SendFailure:
            failed = True
            raise
        except Exception as exc:
            failed = True
            raise SendFailure.of(exc) from exc
        finally:
            # A failed attempt keeps its bytes: the next one resumes from them.
            self._discard(paths, keep=failed)

    def _discard(self, paths: Sequence[str], *, keep: bool = False) -> None:
        """Delete temp files and say what actually left the disk.

        The log line is the only proof an operator gets that a 1.6 GB video did not
        stay behind, so it reports the freed bytes instead of a bare count. A failed
        attempt keeps its file on purpose (see _resume_target): the retry would
        otherwise download the same video again from zero. The age sweep in the
        maintenance loop is what removes whatever nobody came back for.
        """
        if keep:
            return
        removed = 0
        freed = 0
        for path in paths:
            try:
                freed += os.path.getsize(path)
            except OSError:
                pass
            existed = os.path.exists(path)
            # The sidecars belong to this file. Deleting only the media would leave one
            # empty .done per successful delivery behind for the age sweep to find.
            self._forget(path)
            if existed:
                removed += 1
        if removed:
            log.info("temp cleaned: %s file(s), %s freed", removed, human_bytes(freed))

    async def _stream_upload(self, message: types.Message):
        """Download a document and upload its parts while they arrive.

        Downloading and uploading use separate capacity on a normal link, so
        overlapping them turns a big video's wall time from download + upload into
        roughly max(download, upload). Nothing is written to disk: every chunk that
        arrives is exactly one upload part. Returns an InputFileBig handle.
        """
        self._reject_oversized(message)
        document = message.document
        size = int(document.size or 0)
        part = PIPELINE_PART
        part_count = (size + part - 1) // part
        file_id = helpers.generate_random_long()
        name = _document_name(message) or f"{message.id}.bin"
        path, resumable = self._resume_target(message, Path(name).suffix or ".bin")
        if resumable and self._resume_ready(path, size):
            # The bytes are already on disk: uploading them beats downloading the
            # same video a second time, which is what every retry used to do.
            log.info("streaming %s: uploading the file the last attempt already has", name)
            self._enter_file()
            try:
                handle = await uploader.upload_file(
                    self.client,
                    path,
                    streams=self.upload_streams,
                    progress=self._progress(f"upload {name}"),
                    governor=self.upload_governor,
                    meter=self._meter_up,
                    gate=self.upload_gate,
                )
            finally:
                self._leave_file()
            # Only a finished upload earns the delete: a failure keeps the bytes.
            self._forget(path)
            return handle
        # Counted before the budget is read so this file takes its own share.
        self._enter_file()
        streams = max(1, min(self._stream_budget(size), part_count))
        uploaders = max(1, min(self.upload_streams, part_count))
        queue: asyncio.Queue = asyncio.Queue(maxsize=uploaders * 2)
        downloaded = 0
        uploaded = 0
        throttled = 0
        # Where the wall clock goes: a full queue means the upload is the bottleneck, an
        # empty one means the download is. Both counters are per file and only logged.
        blocked_down = 0.0
        idle_up = 0.0
        # How long one getFile request takes: the only way to tell a slow link from a
        # slow file is to time the requests themselves.
        requests = 0
        request_time = 0.0
        # Seconds spent waiting before the bytes move: throttle window, gate, pacer.
        where: dict[str, float] = {}
        started = time.monotonic()
        down_progress = self._progress(f"download {message.id}")
        up_progress = self._progress(f"upload {name}")
        log.info(
            "streaming %s (%s): %d parts, %d down / %d up streams",
            name,
            human_bytes(size),
            part_count,
            streams,
            uploaders,
        )
        # Parts are also written to a temp file so a retry does not download them
        # again. Nothing is kept when the disk has no room for it: the pipeline then
        # behaves exactly as it did before.
        fd: int | None = None
        map_fd: int | None = None
        have = bytearray(part_count)
        if resumable and self._room_for(size):
            map_path = self._stream_map(path)
            try:
                try:
                    same_size = os.path.getsize(path) == size
                except OSError:
                    same_size = False
                if same_size and os.path.exists(map_path):
                    with open(map_path, "rb") as known:
                        seen = known.read(part_count)
                    have[: len(seen)] = seen
                map_fd = os.open(map_path, os.O_RDWR | os.O_CREAT, 0o600)
                os.ftruncate(map_fd, part_count)
                if not same_size:
                    os.pwrite(map_fd, bytes(part_count), 0)
                    have = bytearray(part_count)
                fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
                os.ftruncate(fd, size)
            except OSError as exc:
                # A full or read-only volume is not a reason to fail the delivery:
                # the pipeline works without a copy on disk, it just cannot resume.
                log.warning("streaming %s: keeping no copy on disk (%s)", name, exc)
                for desc in (fd, map_fd):
                    if desc is not None:
                        try:
                            os.close(desc)
                        except OSError:
                            continue
                fd = map_fd = None
                have = bytearray(part_count)
            kept = sum(have)
            if kept:
                log.info("streaming %s: %d of %d parts are already on disk", name, kept, part_count)

        async def download(index: int) -> None:
            nonlocal downloaded, blocked_down, requests, request_time
            offset = index * part
            stride = part * streams
            while offset < size:
                at = offset // part
                chunk = b""
                if fd is not None and have[at]:
                    # This part survived the last attempt: hand it over from disk
                    # instead of spending a GetFile on bytes already paid for.
                    chunk = os.pread(fd, part, offset)
                    if len(chunk) < min(part, size - offset):
                        # The bitmap says this part is here but the bytes are not:
                        # clearing the bit and asking again is the only safe move,
                        # because a hole would be uploaded as a complete file.
                        log.warning("streaming %s: part %s is short on disk, asking again", name, at)
                        if map_fd is not None:
                            os.pwrite(map_fd, b"\x00", at)
                        chunk = b""
                if not chunk:
                    asked = time.monotonic()
                    chunk = await self._chunk(message, offset, part, stats=where)
                    request_time += time.monotonic() - asked
                    requests += 1
                    if chunk and fd is not None:
                        os.pwrite(fd, chunk, offset)
                        if map_fd is not None:
                            os.pwrite(map_fd, bytes([1]), at)
                if not chunk:
                    break
                before = time.monotonic()
                await queue.put((at, chunk))
                blocked_down += time.monotonic() - before
                downloaded += len(chunk)
                down_progress(downloaded, size)
                offset += stride

        async def upload() -> None:
            nonlocal uploaded, throttled, idle_up
            while True:
                before = time.monotonic()
                item = await queue.get()
                idle_up += time.monotonic() - before
                if item is None:
                    return
                index, data = item
                waited = await uploader.save_part(
                    self.client,
                    file_id,
                    index,
                    part_count,
                    data,
                    name=name,
                    governor=self.upload_governor,
                    meter=self._meter_up,
                    gate=self.upload_gate,
                )
                throttled += waited
                uploaded += len(data)
                up_progress(uploaded, size)

        async def coordinator(downloads: list[asyncio.Task], uploads: list[asyncio.Task]) -> None:
            # Only stop the uploaders once every byte has been queued.
            await asyncio.gather(*downloads)
            for _ in uploads:
                await queue.put(None)

        downloads = [asyncio.create_task(download(index), name=f"down-{index}") for index in range(streams)]
        uploads = [asyncio.create_task(upload(), name=f"up-{index}") for index in range(uploaders)]
        tasks = [*downloads, *uploads, asyncio.create_task(coordinator(downloads, uploads), name="pipe")]
        complete = False
        try:
            done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_EXCEPTION)
            failure = next((task.exception() for task in done if not task.cancelled() and task.exception()), None)
            if failure is not None:
                raise failure
            if pending:
                await asyncio.gather(*pending)
            complete = True
        finally:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            self._leave_file()
            for desc in (fd, map_fd):
                if desc is not None:
                    os.close(desc)
            # A failure keeps the parts for the retry; a success has no use for them.
            if complete or not resumable:
                self._forget(path)
        elapsed = max(1e-6, time.monotonic() - started)
        log.info(
            "streamed %s (%s) straight to the server in %.1fs (down %.2f / up %.2f MB/s, "
            "downloaders blocked %.0fs, uploaders idle %.0fs, dc %s, %d requests at %.2fs "
            "(throttle %.0fs, gate %.0fs, pacer %.0fs, net %.0fs, self-wait %.0fs, dc rate %.1f)%s)",
            name,
            human_bytes(size),
            elapsed,
            downloaded / elapsed / 1048576,
            uploaded / elapsed / 1048576,
            blocked_down,
            idle_up,
            getattr(document, "dc_id", None),
            requests,
            request_time / requests if requests else 0.0,
            where.get("throttle", 0.0),
            where.get("gate", 0.0),
            where.get("pacer", 0.0),
            where.get("net", 0.0),
            where.get("sleep", 0.0),
            self._pacer_for(self._dc_of(message)).rate,
            f", {throttled} flood waits" if throttled else "",
        )
        return types.InputFileBig(file_id, part_count, name)

    async def _download_album(self, messages: Sequence[types.Message]) -> list[str | None]:
        """Download album media concurrently, dropping what Telegram will not hand over.

        One attachment that cannot be fetched used to fail the whole album, and with it
        the whole comment thread: the same file came back every ten minutes for hours
        while everything queued behind it waited. A file that keeps collecting penalties
        is left out (and says so in the log) so the rest of the album still arrives.
        """
        semaphore = asyncio.Semaphore(self.download_concurrency)

        async def one(message: types.Message) -> str | None:
            async with semaphore:
                try:
                    return await self._download(message)
                except SendFailure as failure:
                    if failure.code != "FILE_STUCK":
                        raise
                    log.warning(
                        "album item %s will not download (%s), sending the rest without it",
                        message.id,
                        failure.message,
                    )
                    return None

        results = await asyncio.gather(*(one(message) for message in messages), return_exceptions=True)
        paths: list[str | None] = [item if isinstance(item, str) else None for item in results]
        failure = next((item for item in results if isinstance(item, BaseException)), None)
        if failure is not None:
            # The items that did arrive stay on disk: the retry of this album would
            # otherwise download them again, and they are already paid for.
            self._discard([path for path in paths if path], keep=True)
            raise failure
        if not any(paths):
            raise SendFailure("FILE_STUCK", "no file of this album could be downloaded", retryable=True)
        return paths

    async def _download_parallel(
        self,
        message: types.Message,
        path: str,
        size: int,
        streams: int | None = None,
        *,
        resumable: bool = False,
    ) -> None:
        """Fetch one document over several streams, writing each chunk in place.

        Each stream keeps up to download_depth requests in flight: the next range is
        already travelling while the previous one is written, so the round trip is
        spent on data instead of on idling. Ranges stay strided, so every byte of the
        file is asked for exactly once and written in order.

        With resumable, a sidecar bitmap names the chunks an earlier attempt already
        wrote: the retry asks only for the holes instead of downloading the file again
        from zero.
        """
        if streams is None:
            streams = self._stream_budget(size)
        depth = max(1, int(getattr(self, "download_depth", 1) or 1))
        total = max(1, (size + DOWNLOAD_CHUNK - 1) // DOWNLOAD_CHUNK)
        done = bytearray(total)
        map_fd: int | None = None
        if resumable:
            map_path = self._part_map(path)
            try:
                same_size = os.path.getsize(path) == size
            except OSError:
                same_size = False
            if same_size and os.path.exists(map_path):
                with open(map_path, "rb") as known:
                    seen = known.read(total)
                done[: len(seen)] = seen
            map_fd = os.open(map_path, os.O_RDWR | os.O_CREAT, 0o600)
            os.ftruncate(map_fd, total)
            if not same_size:
                # A file of another size is not the one this bitmap describes, and a
                # map left by a torn write is worse than no map at all.
                os.pwrite(map_fd, bytes(total), 0)
                done = bytearray(total)
        missing = [index for index in range(total) if not done[index]]
        written = sum(
            min(DOWNLOAD_CHUNK, size - index * DOWNLOAD_CHUNK) for index in range(total) if done[index]
        )
        if written:
            log.info("download %s: resuming at %s of %s", message.id, human_bytes(written), human_bytes(size))
        progress = self._progress(f"download {message.id}")
        pending: list[asyncio.Task] = []
        try:
            with open(path, "r+b" if resumable and os.path.exists(path) else "w+b") as handle:
                handle.truncate(size)

                def store(index: int, offset: int, chunk: bytes) -> None:
                    nonlocal written
                    handle.seek(offset)
                    handle.write(chunk)
                    written += len(chunk)
                    if map_fd is not None:
                        os.pwrite(map_fd, bytes([1]), index)
                    progress(written, size)

                async def one(lane: list[int]) -> None:
                    queue: list[tuple[int, int, asyncio.Task]] = []
                    for index in lane:
                        offset = index * DOWNLOAD_CHUNK
                        length = (
                            DOWNLOAD_CHUNK
                            if media_size(message)
                            else min(DOWNLOAD_CHUNK, size - offset)
                        )
                        task = asyncio.create_task(self._chunk(message, offset, length))
                        pending.append(task)
                        queue.append((index, offset, task))
                        while len(queue) >= depth:
                            at, start, head = queue.pop(0)
                            chunk = await head
                            pending.remove(head)
                            if not chunk:
                                for _at, _start, extra in queue:
                                    extra.cancel()
                                return
                            store(at, start, chunk)
                    while queue:
                        at, start, head = queue.pop(0)
                        chunk = await head
                        pending.remove(head)
                        if chunk:
                            store(at, start, chunk)

                lanes = [missing[index::streams] for index in range(streams)]
                try:
                    await asyncio.gather(*(one(lane) for lane in lanes))
                finally:
                    # A failing stream must not leave its neighbours requests running:
                    # they would keep spending the account budget on a file nobody wants.
                    # Tasks that already finished are gathered too: an exception nobody
                    # awaited is reported as "Task exception was never retrieved" long
                    # after the delivery that caused it is gone.
                    leftover = list(pending)
                    for task in leftover:
                        if not task.done():
                            task.cancel()
                    if leftover:
                        await asyncio.gather(*leftover, return_exceptions=True)
        finally:
            if map_fd is not None:
                os.close(map_fd)

    async def _throttle_wait(self) -> None:
        """Sleep until the account-wide back-off expires, if one is running."""
        while True:
            delay = self._throttle_until - time.monotonic()
            if delay <= 0:
                return
            await asyncio.sleep(min(delay, MAX_THROTTLE_SLEEP))

    def _pause_for_flood(self, message: types.Message, exc: BaseException, dc_id: int = 0) -> float:
        """Hold back the datacenter that pushed back, not the whole account.

        Returns the seconds this file has to wait on its own, and only when the file
        is the odd one out: the same attachment collecting penalties while its
        datacenter serves everything else cleanly is the file's problem, and letting
        it drag the DC's pacer to the floor would punish its neighbours for hours.

        The pause itself is taken by the pacer's clock (see `RequestPacer.hold`), so
        no stream ever sleeps while holding a download permit. Penalties used to be
        paid inside the gate, and sixteen streams each sleeping 2.5s parked the whole
        gate: the next file waited 1703 seconds for a permit.
        """
        wait = min(MAX_THROTTLE_SLEEP, max(1.0, float(getattr(exc, "seconds", 0) or 0) + 0.5))
        now = time.monotonic()
        pacer = self._pacer_for(dc_id)
        # Every call counts here: sixteen streams of one file asking a datacenter for
        # 64 chunks a second is a burst against that datacenter's budget, whatever the
        # files are. Only the account pacer must not hear it (see _chunk).
        pacer.on_throttled()
        pacer.hold(wait)
        if dc_id <= 0:
            # Nothing to scope the pause to (a web preview, say): fall back to the
            # account-wide window that every download waits out.
            deadline = now + wait
            if deadline > self._throttle_until:
                self._throttle_until = deadline
                log.info(
                    "download %s is throttled (%s), pausing the account for %.1fs",
                    message.id,
                    type(exc).__name__,
                    wait,
                )
            return 0.0
        files = self._dc_penalised.setdefault(dc_id, {})
        files[message.id] = now
        for key in [key for key, stamp in files.items() if now - stamp > FILE_FLOOD_WINDOW]:
            files.pop(key, None)
        if len(files) > 1:
            # Several files of this DC were refused inside the window, so it is the
            # datacenter's budget talking and the pacer above is the only answer it
            # gets. Sleeping here would stack a per-stream delay on top of a limit
            # that is already global for this DC -- which is exactly how a 976 MB
            # download spent 5510 of its 548 seconds asleep.
            log.debug(
                "download %s is throttled (%s) with %s other file(s) of dc%s; holding dc%s for %.1fs",
                message.id,
                type(exc).__name__,
                len(files) - 1,
                dc_id,
                dc_id,
                wait,
            )
            return 0.0
        seen = [stamp for stamp in self._file_floods.get(message.id, []) if now - stamp < FILE_FLOOD_WINDOW]
        seen.append(now)
        self._file_floods[message.id] = seen
        if len(self._file_floods) > 256:
            for key in [key for key, stamps in self._file_floods.items() if not stamps or now - stamps[-1] > FILE_FLOOD_WINDOW]:
                self._file_floods.pop(key, None)
        if len(seen) > FILE_FLOOD_BUDGET and self._active_files > 1:
            log.debug(
                "download %s is throttled on its own (%s) after %s penalties, waiting %.1fs",
                message.id,
                type(exc).__name__,
                len(seen),
                wait,
            )
            return wait
        return 0.0

    @staticmethod
    def _flood_backoff(exc: BaseException, floods: int) -> float:
        """How long this file sits out after its `floods`-th refusal.

        Telegram's seconds are a floor, not a budget: the same range asked for again
        exactly that long later is refused again. Doubling the wait each time costs a
        few minutes on a file that would not come down anyway, and keeps a single
        attachment from spending twenty of the account's penalties in one minute.
        """
        base = min(MAX_THROTTLE_SLEEP, max(1.0, float(getattr(exc, "seconds", 0) or 0) + 0.5))
        return min(MAX_THROTTLE_SLEEP, base * (2 ** min(5, max(0, floods - 1))))

    def _count(self, *, down: int = 0, up: int = 0) -> None:
        """Report moved bytes to the traffic meter.

        Accounting must never be able to fail a delivery: a broken meter loses a
        number in a chart, an exception here loses the post.
        """
        if self.meter is None or not self.account_id or (down <= 0 and up <= 0):
            return
        try:
            self.meter.add(self.account_id, down, up)
        except Exception as exc:
            log.debug("traffic meter rejected %s down / %s up: %s", down, up, exc)

    def _meter_up(self, size: int) -> None:
        self._count(up=int(size or 0))

    async def read_range(self, message: types.Message, offset: int, length: int) -> bytes:
        """One ranged read for callers outside the delivery pipeline (the RSS proxy).

        Goes through the same gate, pacer and account throttle window as a delivery:
        a subscriber must not be able to spend the account's quota behind the worker's
        back.
        """
        return await self._chunk(message, offset, length)

    async def _chunk(
        self, message: types.Message, offset: int, length: int, stats: dict[str, float] | None = None
    ) -> bytes:
        """Fetch one byte range of a file, waiting out Telegram's throttling.

        Telegram caps GetFile per account; past the cap it answers FLOOD_PREMIUM_WAIT
        for a few seconds. Sleeping and asking for the same range again is far
        cheaper than failing the delivery, and the gate plus the pacer keep the
        account from getting there in the first place.
        """
        # A chunk that comes after a refresh must use the renewed reference too: the
        # caller keeps its own message object, so the renewal is looked up here.
        message = self._fresh(message)
        dc_id = self._dc_of(message)
        pacer = self._pacer_for(dc_id)
        attempt = 0
        floods = 0
        refreshes = 0
        while attempt < CHUNK_RETRIES and floods < FLOOD_CHUNK_RETRIES:
            # Where the seconds go, when a caller asks: a chunk that waits four seconds
            # for a gate permit is a different problem from one Telegram is slow to serve.
            asked = time.monotonic()
            await self._throttle_wait()
            self._spend(stats, "throttle", time.monotonic() - asked)
            # Spacing is not capacity: waiting for a slot must happen outside the gate,
            # or one file's back-off parks a permit for every other file.
            asked = time.monotonic()
            await self.download_pacer.wait()
            await pacer.wait()
            self._spend(stats, "pacer", time.monotonic() - asked)
            sleep_for = 0.0
            expired = False
            asked = time.monotonic()
            await self.download_gate.acquire()
            self._spend(stats, "gate", time.monotonic() - asked)
            try:
                asked = time.monotonic()
                data = await fetch_range(self.client, message, offset, length)
                self._spend(stats, "net", time.monotonic() - asked)
            except (errors.FileReferenceExpiredError, errors.FileReferenceInvalidError):
                # Handled below, once the permit is back: renewing the reference is a
                # request of its own and must not hold a download slot.
                expired = True
            except errors.FloodError as exc:
                floods += 1
                sleep_for = max(
                    self._pause_for_flood(message, exc, dc_id), self._flood_backoff(exc, floods)
                )
                # The pacer's own burst window decides whether this is worth slowing
                # every download the account runs: one refusal is an unlucky file, and
                # two datacenters refused inside five seconds is the account over its
                # budget. Counting calls instead let DC4 alone throttle DC1 and DC5,
                # which had never been refused at all, down to a quarter of their rate.
                self.download_pacer.on_throttled(dc_id)
            except errors.RPCError as exc:
                # Everything else Telegram can say about a range (a dead file
                # reference, an offset past the end) is worth one line with the
                # numbers that caused it; the delivery then decides what to do.
                log.warning(
                    "download %s chunk at %s (%s bytes) failed: %s", message.id, offset, length, exc
                )
                raise
            except (ConnectionError, TimeoutError, OSError) as exc:
                attempt += 1
                if attempt >= CHUNK_RETRIES:
                    raise
                log.info("download %s chunk failed (%s), retrying", message.id, str(exc) or type(exc).__name__)
                sleep_for = float(attempt)
            else:
                self.download_pacer.on_clean()
                pacer.on_clean()
                if data:
                    self._count(down=len(data))
                return data
            finally:
                self.download_gate.release()
            if expired:
                refreshes += 1
                if refreshes > REFERENCE_REFRESHES:
                    raise SendFailure(
                        "FILE_REFERENCE_EXPIRED",
                        "文件引用反复过期，无法继续下载",
                        retryable=True,
                    )
                fresh = await self._refresh_reference(message)
                if fresh is None:
                    raise SendFailure(
                        "FILE_REFERENCE_EXPIRED",
                        "文件引用已过期，且无法重新读取这条消息",
                        retryable=True,
                    )
                message = fresh
                log.info("download %s: file reference renewed (%s), continuing at %s", message.id, refreshes, offset)
                continue
            if sleep_for > 0:
                # Counted and slept after the permit went back: a 25 second penalty is
                # this file's problem, not the account's.
                self._spend(stats, "sleep", sleep_for)
                await asyncio.sleep(sleep_for)
        size = int(media_size(message) or 0)
        raise SendFailure(
            "FILE_STUCK",
            f"Telegram kept throttling this file ({floods} penalties, dc{dc_id}, "
            f"{human_bytes(size) if size else 'size unknown'}), it will not download",
            retryable=True,
        )

    @staticmethod
    def _spend(stats: dict[str, float] | None, key: str, seconds: float) -> None:
        if stats is not None:
            stats[key] = stats.get(key, 0.0) + seconds

    @staticmethod
    def _reference_identity(message: types.Message) -> tuple:
        document = getattr(message, "document", None)
        return (
            int(getattr(message, "chat_id", 0) or 0),
            int(getattr(message, "id", 0) or 0),
            str(getattr(document, "id", "") or ""),
            int(getattr(document, "size", 0) or 0),
            str(getattr(document, "access_hash", "") or ""),
            int(getattr(document, "dc_id", 0) or 0),
        )

    def _fresh(self, message: types.Message) -> types.Message:
        """The renewed copy of a message, if still valid for this document."""
        key = self._reference_identity(message)
        if not key[0] or not key[1]:
            return message
        cached = self._refreshed.get(key)
        if cached is None:
            return message
        stored_at, fresh = cached
        if time.monotonic() - stored_at > REFERENCE_TTL:
            self._refreshed.pop(key, None)
            return message
        if self._reference_identity(fresh) != key:
            self._refreshed.pop(key, None)
            return message
        return fresh

    async def _refresh_reference(self, message: types.Message) -> types.Message | None:
        """Read the message again so Telegram hands out a new file reference.

        The bytes already uploaded stay valid and the offset is unchanged, so this
        turns an expired reference into one extra request instead of a delivery that
        starts the whole file over.  The renewed message must describe the same
        peer/document; a changed message is never allowed to swap the bytes under
        an in-flight read.  Concurrent refreshes for one key share one request.
        """
        key = self._reference_identity(message)
        peer, message_id = key[0], key[1]
        if not peer or not message_id:
            return None
        lock = self._reference_locks.setdefault(key, asyncio.Lock())
        async with lock:
            cached = self._fresh(message)
            if cached is not message:
                return cached
            await self.download_pacer.wait()
            try:
                found = await self.client.get_messages(int(peer), ids=[int(message_id)])
            except errors.FloodError:
                # A FloodWait is an account-level deadline, not a broken file
                # reference.  Returning None here used to turn it into a
                # retryable FILE_REFERENCE_EXPIRED and hid the server window.
                raise
            except Exception as exc:  # a failed renewal just fails the delivery
                log.debug("download %s: could not renew the file reference (%s)", message_id, exc)
                return None
            fresh = found[0] if isinstance(found, list) and found else found
            if fresh is None or getattr(fresh, "media", None) is None:
                return None
            if self._reference_identity(fresh) != key:
                log.warning("download %s: renewed message changed its document identity", message_id)
                return None
            self._refreshed[key] = (time.monotonic(), fresh)
            while len(self._refreshed) > REFERENCE_CACHE:
                self._refreshed.pop(next(iter(self._refreshed)))
            # Never evict a lock that is held or has a waiter: unlinking it would
            # let a second refresh create a parallel lock for the same identity.
            while len(self._reference_locks) > REFERENCE_CACHE:
                for stale_key, stale_lock in list(self._reference_locks.items()):
                    if stale_key != key and not stale_lock.locked():
                        self._reference_locks.pop(stale_key, None)
                        break
                else:
                    break
            return fresh

    def _reject_oversized(self, message: types.Message) -> None:
        """Refuse a file Telegram would not accept, before spending bandwidth on it."""
        document = getattr(message, "document", None)
        if document is not None and document.size and document.size > self.max_upload_bytes:
            raise SendFailure(
                "TOO_BIG",
                f"file is {document.size} bytes, above the {human_bytes(self.max_upload_bytes)} upload limit",
                fatal=True,
            )

    @staticmethod
    def _file_size(message: types.Message) -> int:
        """Bytes of the message's media, for photos as well as documents."""
        return media_size(message)

    def _resume_target(self, message: types.Message, suffix: str) -> tuple[str, bool]:
        """Where this delivery's copy of a message lives, and whether it can resume.

        A retry used to start from byte zero, so a comment thread that died at 90% of
        a 2 GB video paid for the whole download again -- 157 rows in the live
        database had moved 446 GB more than they reported. Keying the temp file on
        (delivery, channel, message) lets the next attempt find the finished file, or
        the chunks the last one already wrote.
        """
        delivery = traffic.CURRENT_DELIVERY.get()
        if delivery is None:
            # Nothing will ever come back for this one (a preview, a test fetch), so
            # there is no state worth keeping.
            handle, path = tempfile.mkstemp(dir=self.temp_dir, suffix=suffix)
            os.close(handle)
            return path, False
        channel = int(getattr(message, "chat_id", 0) or 0)
        return str(self.temp_dir / f"d{int(delivery)}_{channel}_{int(message.id)}{suffix}"), True

    @staticmethod
    def _part_map(path: str) -> str:
        return path + ".map"

    @staticmethod
    def _stream_map(path: str) -> str:
        """Bitmap of the pipeline parts, which are 1 MB: never share the .map."""
        return path + ".parts"

    @staticmethod
    def _done_mark(path: str) -> str:
        return path + ".done"

    def _resume_ready(self, path: str, size: int) -> bool:
        """Whether an earlier attempt already wrote this file, whole."""
        try:
            return os.path.getsize(path) == size and os.path.exists(self._done_mark(path))
        except OSError:
            return False

    def _mark_done(self, path: str) -> None:
        try:
            with open(self._done_mark(path), "wb"):
                pass
            for stale in (self._part_map(path), self._stream_map(path)):
                try:
                    os.unlink(stale)
                except OSError:
                    continue
        except OSError:
            log.debug("could not mark %s as complete", path)

    def _forget(self, path: str) -> None:
        for name in (path, self._part_map(path), self._stream_map(path), self._done_mark(path)):
            try:
                os.unlink(name)
            except OSError:
                continue

    def _room_for(self, size: int) -> bool:
        """Whether the disk can hold this file's resume state on top of the rest."""
        try:
            free = shutil.disk_usage(self.temp_dir).free
        except OSError:
            return False
        return free > size * RESUME_FREE_FACTOR

    async def _download(self, message: types.Message) -> str:
        self._reject_oversized(message)
        document = message.document
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        suffix = ""
        if getattr(message, "photo", None) is not None:
            # Telethon only treats a local file as a photo when it looks like an image.
            suffix = ".jpg"
        elif document is not None:
            for attr in document.attributes or []:
                if isinstance(attr, types.DocumentAttributeFilename) and attr.file_name:
                    suffix = Path(attr.file_name).suffix
                    break
            if not suffix and document.mime_type:
                suffix = mimetypes.guess_extension(document.mime_type) or ""
        path, resumable = self._resume_target(message, suffix)
        size = self._file_size(message)
        if resumable and not self._room_for(size):
            # A kept file is only worth its space while the volume has room for it
            # three times over: otherwise a queue of failed videos fills the disk.
            self._forget(path)
            resumable = False
        if resumable and size > 0 and self._resume_ready(path, size):
            # The last attempt already had the whole file: it died on the upload, so
            # downloading it again would spend the account's budget for nothing.
            log.info("download %s: reusing the file the last attempt finished", message.id)
            return path
        self._enter_file()
        try:
            if size > PARALLEL_DOWNLOAD_BYTES:
                await self._download_parallel(message, path, size, resumable=resumable)
                downloaded = path if os.path.getsize(path) == size else None
            elif size > 0:
                downloaded = await self._download_small(message, path, size, resumable=resumable)
            else:
                downloaded = await self._download_unmetered(message, path)
        except SendFailure as failure:
            # Already carries the code the caller needs to tell a stuck file from a
            # dead one; re-classifying it here would turn FILE_STUCK into UNKNOWN.
            # A retryable failure keeps its bytes: that is the whole point.
            if not (resumable and failure.retryable):
                self._forget(path)
            raise
        except Exception as exc:
            failure = SendFailure.of(exc)
            if not (resumable and failure.retryable):
                self._forget(path)
            raise failure from exc
        finally:
            self._leave_file()
        if not downloaded:
            self._forget(path)
            raise SendFailure("MEDIA_EMPTY", "download returned no file", fatal=True)
        if resumable:
            self._mark_done(path)
        return downloaded if isinstance(downloaded, str) else path

    async def _download_small(
        self, message: types.Message, path: str, size: int, *, resumable: bool = False
    ) -> str | None:
        """Fetch a small file through the same gate and pacer as a big one.

        Anything up to 8 MB used to go through `client.download_media`, which knows
        nothing about the account's gate, its pacer or its throttle window. A comment
        album full of photos could push the account over its GetFile budget while the
        pacer never saw one of those requests -- and then the paced downloads paid for
        them with penalties that shrank a rate they had not overspent.
        """
        start = 0
        if resumable:
            try:
                start = min(os.path.getsize(path), size)
            except OSError:
                start = 0
            # Only whole chunks are ever written, so anything past the last boundary
            # is a torn write: ask for that chunk again from its own start.
            start -= start % DOWNLOAD_CHUNK
        written = start
        progress = self._progress(f"download {message.id}")
        # "ab" keeps what the last attempt wrote; truncating to the last whole chunk
        # drops a torn tail before the rest is appended.
        with open(path, "ab" if resumable else "wb") as handle:
            handle.truncate(start)
            offset = start
            while offset < size:
                # Ask for a full chunk even at the tail: fetch_range clamps to
                # the document size and trims, so a short request is never
                # refused as an odd limit and the reader never over-reads.
                chunk = await self._chunk(message, offset, DOWNLOAD_CHUNK)
                if not chunk:
                    break
                handle.write(chunk)
                written += len(chunk)
                offset += len(chunk)
                progress(written, size)
        return path if written >= size else None

    async def _download_unmetered(self, message: types.Message, path: str) -> str | None:
        """Fallback for media whose size Telegram will not tell us."""
        dc_id = self._dc_of(message)
        pacer = self._pacer_for(dc_id)
        attempt = 0
        floods = 0
        while attempt < CHUNK_RETRIES and floods < FLOOD_CHUNK_RETRIES:
            await self._throttle_wait()
            await self.download_pacer.wait()
            await pacer.wait()
            try:
                async with self.download_gate:
                    downloaded = await self.client.download_media(
                        message, file=path, progress_callback=self._progress(f"download {message.id}")
                    )
                self.download_pacer.on_clean()
                pacer.on_clean()
                target = downloaded if isinstance(downloaded, str) else path
                size = os.path.getsize(target) if target and os.path.exists(target) else 0
                if not size:
                    # download_media hands back the path even when Telegram sent no
                    # bytes at all; uploading that empty file makes the destination
                    # refuse the whole album with MediaInvalidError.
                    raise SendFailure("MEDIA_EMPTY", "Telegram returned no data for this file", fatal=True)
                self._count(down=size)
                return target
            except errors.FloodError as exc:
                floods += 1
                local = max(
                    self._pause_for_flood(message, exc, dc_id), self._flood_backoff(exc, floods)
                )
                self.download_pacer.on_throttled(dc_id)
                await asyncio.sleep(local)
            except (ConnectionError, TimeoutError, OSError) as exc:
                attempt += 1
                if attempt >= CHUNK_RETRIES:
                    raise
                log.info("download %s chunk failed (%s), retrying", message.id, str(exc) or type(exc).__name__)
                await asyncio.sleep(float(attempt))
        raise SendFailure("DOWNLOAD_THROTTLED", "Telegram kept throttling the download", retryable=True)

    async def _upload(self, path: str):
        """Upload a file over several streams; small files are left to Telethon."""
        if os.path.getsize(path) <= uploader.BIG_FILE_BYTES:
            return path
        return await uploader.upload_file(
            self.client,
            path,
            streams=self.upload_streams,
            progress=self._progress(f"upload {Path(path).name}"),
            governor=self.upload_governor,
            meter=self._meter_up,
            gate=self.upload_gate,
        )

    async def upload_library_range(
        self,
        path: str,
        offset: int,
        length: int,
        *,
        name: str,
        progress=None,
        streams: int | None = None,
    ):
        """Upload one byte range of a library file, using the account's budget.

        Kept on `Sender` so a library import shares the upload gate and flood
        governor with the delivery workers instead of opening a second, invisible
        set of Telegram streams.
        """
        return await uploader.upload_range(
            self.client,
            path,
            offset,
            length,
            name=name,
            streams=self.upload_streams if streams is None else streams,
            progress=progress or self._progress(f"upload {name}"),
            governor=self.upload_governor,
            meter=self._meter_up,
            gate=self.upload_gate,
        )

    async def send_library_document(
        self,
        dst,
        file,
        *,
        name: str,
        caption: str = "",
        mime: str = "",
        silent: bool = True,
        playable: bool = False,
        duration: int = 0,
        width: int = 0,
        height: int = 0,
        random_id: int | None = None,
        expected_size: int | None = None,
    ):
        """Send one library part as a document, or as a playable video.

        A single whole MP4/MOV can carry `DocumentAttributeVideo`; Telegram then
        renders it in the video player without re-encoding the bytes. Split parts
        are opaque byte ranges and must stay documents, otherwise every part would
        look like a broken movie. Photos stay documents too: the original bytes
        matter for WebDAV and SHA-256 verification.
        """
        attributes: list = [types.DocumentAttributeFilename(file_name=name)]
        if playable:
            attributes.append(
                types.DocumentAttributeVideo(
                    duration=max(0, int(duration)),
                    w=max(0, int(width)),
                    h=max(0, int(height)),
                    supports_streaming=True,
                )
            )
        kwargs: dict = {
            "force_document": not playable,
            "attributes": attributes,
        }
        if playable:
            kwargs["supports_streaming"] = True
        if mime:
            kwargs["mime_type"] = mime
        if random_id is not None:
            # send_file() accepts **kwargs but drops random_id, so a retried
            # manifest could be posted twice. Upload the small document first and
            # send it through the raw request, which carries the idempotency key.
            # The library path already uploaded the byte range and passes an
            # InputFile/InputFileBig handle. Uploading it again would send the
            # wrong object and waste a second transfer; only paths need upload.
            if isinstance(file, (types.InputFile, types.InputFileBig)):
                handle = file
            else:
                handle = await self.client.upload_file(file)
            media = types.InputMediaUploadedDocument(
                file=handle,
                mime_type=mime or "application/octet-stream",
                attributes=attributes,
                force_file=not playable,
            )
            result = await self.client(
                functions.messages.SendMediaRequest(
                    dst,
                    media,
                    message=caption,
                    silent=silent,
                    random_id=int(random_id),
                )
            )
            # Only an UpdateMessageID matching this durable random_id, plus a
            # message with the right peer/document/caption, proves this send.
            return message_from_send_response(
                result,
                dst=dst,
                random_id=int(random_id),
                caption=caption,
                expected_size=expected_size,
            )
        return await self.client.send_file(
            dst,
            file,
            caption=caption,
            silent=silent,
            **kwargs,
        )

    async def _send_path(self, dst, file, *, message: types.Message, caption: str, entities, silent: bool):
        """Send a downloaded file, keeping photos as photos and documents as documents.

        `file` is either a path on disk or an already uploaded handle.
        """
        kwargs = self._media_kwargs(message)
        thumb_path = None
        if getattr(message, "document", None) is not None and not kwargs.get("force_document"):
            # A fresh upload has no server-side thumbnail: Telegram only shows the
            # cover the client supplies, so re-upload the source video's own frame.
            thumb_path = await self._download_thumb(message)
            if thumb_path:
                kwargs["thumb"] = thumb_path
        local_path = file if isinstance(file, str) else None
        if isinstance(file, str):
            # Upload before sending: Telethon would push the parts one by one over a
            # single connection, which is what makes a 1.6 GB video take half an hour.
            file = await self._upload(file)
        try:
            result = await self.client.send_file(
                dst,
                file,
                caption=caption,
                formatting_entities=entities,
                silent=silent,
                **kwargs,
            )
            if local_path is not None and isinstance(file, str) and os.path.exists(local_path):
                # A handle means save_part already counted it; a path means Telethon
                # pushed the parts itself and nothing has been counted yet.
                self._count(up=os.path.getsize(local_path))
            return result
        except Exception as exc:
            if getattr(message, "photo", None) is None or not _photo_rejected(exc):
                raise
            log.info("photo rejected on upload (%s); retrying as document", type(exc).__name__)
            return await self.client.send_file(
                dst,
                file,
                caption=caption,
                formatting_entities=entities,
                silent=silent,
                force_document=True,
            )
        finally:
            if thumb_path:
                try:
                    os.unlink(thumb_path)
                except OSError:
                    pass

    def _streamable(self, message: types.Message) -> bool:
        """Whether this item can be piped from the download straight into the upload."""
        document = getattr(message, "document", None)
        return self.stream_transfers and document is not None and int(document.size or 0) >= PIPELINE_BYTES

    async def _preupload_document(self, dst, path: str, message: types.Message, kwargs: dict):
        """Upload one album item from disk, then store it as a document."""
        uploaded = await uploader.upload_file(
            self.client,
            path,
            streams=self.upload_streams,
            progress=self._progress(f"upload {Path(path).name}"),
            governor=self.upload_governor,
            meter=self._meter_up,
            gate=self.upload_gate,
        )
        return await self._materialise(dst, uploaded, message, kwargs)

    async def _materialise(self, dst, uploaded, message: types.Message, kwargs: dict):
        """Store an already-uploaded file as a document, cover included.

        Albums are assembled by Telethon without a thumb argument, so a video sent that
        way reaches Telegram without a preview. Uploading it here stores the cover on the
        server, and the returned InputMediaDocument is then referenced as-is.
        """
        thumb_path = None
        if not kwargs.get("force_document"):
            thumb_path = await self._download_thumb(message)
        try:
            thumb_file = None
            if thumb_path:
                thumb_file = await self.client.upload_file(thumb_path)
                self._count(up=os.path.getsize(thumb_path))
            media = types.InputMediaUploadedDocument(
                file=uploaded,
                mime_type=kwargs.get("mime_type") or message.document.mime_type or "application/octet-stream",
                attributes=list(kwargs.get("attributes") or message.document.attributes or []),
                thumb=thumb_file,
            )
            result = await self.client(functions.messages.UploadMediaRequest(dst, media=media))
            document = getattr(result, "document", None)
            if document is None:
                raise SendFailure("MEDIA_EMPTY", "uploaded document was not stored", fatal=True)
            return utils.get_input_media(document, supports_streaming=bool(kwargs.get("supports_streaming")))
        finally:
            if thumb_path:
                try:
                    os.unlink(thumb_path)
                except OSError:
                    pass

    async def _download_thumb(self, message: types.Message) -> str | None:
        """Fetch the source document's largest static thumbnail, if it has one."""
        document = getattr(message, "document", None)
        thumbs = list(getattr(document, "thumbs", None) or [])
        static = [
            t
            for t in thumbs
            if isinstance(t, (types.PhotoSize, types.PhotoCachedSize, types.PhotoStrippedSize))
        ]
        if not static:
            return None
        thumb = max(static, key=lambda t: (getattr(t, "w", 0) or 0) * (getattr(t, "h", 0) or 0))
        self.temp_dir.mkdir(parents=True, exist_ok=True)
        handle, path = tempfile.mkstemp(dir=self.temp_dir, suffix=".jpg")
        os.close(handle)
        try:
            downloaded = await self.client.download_media(message, file=path, thumb=thumb)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("thumbnail download failed for message %s: %s", getattr(message, "id", "?"), exc)
            downloaded = None
        if not downloaded:
            try:
                os.unlink(path)
            except OSError:
                pass
            return None
        target = downloaded if isinstance(downloaded, str) else path
        if os.path.exists(target):
            self._count(down=os.path.getsize(target))
        return target

    @staticmethod
    def _media_kwargs(message: types.Message) -> dict:
        if getattr(message, "photo", None) is not None:
            # No attributes: Telethon uploads a .jpg as a real photo, not a file attachment.
            return {"force_document": False}
        document = message.document
        if document is None:
            return {}
        attributes = [
            attr
            for attr in document.attributes or []
            if isinstance(
                attr,
                (
                    types.DocumentAttributeFilename,
                    types.DocumentAttributeAudio,
                    types.DocumentAttributeVideo,
                    types.DocumentAttributeAnimated,
                ),
            )
        ]
        playable = any(
            isinstance(attr, (types.DocumentAttributeVideo, types.DocumentAttributeAudio, types.DocumentAttributeAnimated))
            for attr in attributes
        )
        # force_document=True makes Telegram store the upload as a generic file (no player),
        # so videos, voice notes and GIFs must go through the normal media path instead.
        kwargs: dict = {"force_document": not playable, "mime_type": document.mime_type}
        if attributes:
            kwargs["attributes"] = attributes
        for attr in attributes:
            if isinstance(attr, types.DocumentAttributeAudio) and attr.voice:
                kwargs["voice_note"] = True
            if isinstance(attr, types.DocumentAttributeVideo):
                if attr.round_message:
                    kwargs["video_note"] = True
                elif attr.supports_streaming:
                    kwargs["supports_streaming"] = True
        return kwargs
