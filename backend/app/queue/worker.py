"""Per-destination delivery workers: claim, send, record, retry."""
from __future__ import annotations

import asyncio
import logging
import time
from contextlib import suppress
from datetime import timedelta
from typing import Any

from sqlalchemy import case, select, update
from telethon.tl import types

from app.db.models import D_FAILED, D_PENDING, D_SENDING, D_SENT, D_SKIPPED, Delivery, Destination, Route, Source
from app.db.session import Database
from app.obs import traffic
from app.pipeline import spam
from app.pipeline.deliver import SendFailure
from app.pipeline.transform import (
    item_filter_reason,
    media_kind,
    mirrors_media,
    post_video_reason,
    text_filter_reason,
    video_skip_reason,
)
from app.telegram.progress import THREAD_OWNER
from app.utils import now

log = logging.getLogger(__name__)

BACKOFF_SECONDS = [1, 5, 30, 120, 600, 1800, 3600, 3600]

# How often a row waiting for its channel's turn writes updated_at. A thread mirroring
# a busy gallery can hold the channel for hours; the rows behind it are already claimed,
# and without a check-in they look exactly like a send that stopped moving.
TURN_HEARTBEAT = 60.0

# Telegram throttling a download says the account is busy, not that the message is
# broken. Spending the attempt budget on it loses content that would have gone
# through an hour later, so these keep retrying at the longest backoff instead.
ENDLESS_RETRY_CODES = frozenset({"DOWNLOAD_THROTTLED"})

# Codes whose cause is almost always permanent, with the budget they get instead of
# max_attempts. A retry re-downloads the file from zero, and MediaEmptyError means the
# media object itself is empty: production spent eight attempts (764 MB) and ten
# attempts on two posts that could never come back. Three tries over six seconds tell
# a hiccup from a file that is gone.
# FILE_STUCK is deliberately not here: it means "this file kept eating penalties while
# the account was busy", which does pass, and a short budget would drop content that
# an hour of patience would have delivered.
SHORT_ATTEMPTS = {"MEDIA_EMPTY": 3}

# Failures that mean "this pair will never work" and should pause the route.
# A single oversized file must not stop the whole rule; it is reported on its own row.
PAUSE_CODES = {"CHAT_WRITE_FORBIDDEN", "CHAT_ADMIN_REQUIRED", "CHANNEL_PRIVATE"}

# How often the thread watchdog looks at whether the transfer is still moving.
WATCHDOG_TICK = 15.0

# A live post must not wait behind history. Backfill rows are created in bulk (a
# channel's last few hundred messages at once) and, in a plain id order, they sit in
# front of everything that arrives afterwards: the queue was FIFO, so a 500-message
# backfill held up real time for an hour. Only backfill is demoted — live and
# catch-up stay in one class, because the messages of one channel must keep the order
# they were read in (a live post jumping over a pending catch-up row would post the
# channel out of sequence). Backfill is the only work that can wait without losing
# anything, so it is starved by design: it drains whenever the live stream is quiet.
_BACKFILL_RANK = case((Delivery.origin == "backfill", 1), else_=0)


def _queue_order():
    """Claim order: live and catch-up first, history last; first in, first out inside each."""
    return (_BACKFILL_RANK, Delivery.id)


async def reset_stuck(db: Database, account_id: int | None = None) -> int:
    """Return interrupted in-flight rows to the queue (called once at startup).

    Scoped to one account: when a second account starts it must not yank the
    deliveries another account is sending right now back into the queue, or the
    same message gets posted twice.
    """
    async with db.write() as session:
        stmt = update(Delivery).where(Delivery.status == D_SENDING)
        if account_id is not None:
            stmt = stmt.where(
                Delivery.route_id.in_(select(Route.id).where(Route.account_id == account_id))
            )
        result = await session.execute(stmt.values(status=D_PENDING, next_attempt_at=now()))
        return result.rowcount or 0


def _root_message(messages: list[types.Message]) -> types.Message:
    """The post's caption carrier: the first message with text, else the first."""
    for message in messages:
        if (getattr(message, "message", "") or "").strip():
            return message
    return messages[0]


class DeliveryWorker:
    """Serialises the deliveries of one rule so the source order stays intact.

    One worker per rule means a media-heavy rule (a 4 GB comment thread) cannot hold
    up a light one; the per-destination rate limiter still keeps Telegram happy.
    Workers built without a route_id own a whole destination instead.
    """

    def __init__(self, runtime, dst_channel_id: int, max_album: int = 10, route_id: int | None = None) -> None:
        self.runtime = runtime
        self.db: Database = runtime.db
        self.dst_channel_id = dst_channel_id
        self.route_id = route_id
        self.max_album = max_album
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()
        self._stopping = False
        # Set when a permission error parked the rule: the queue stays untouched
        # until the operator fixes the rights and switches the rule back on.
        self._halt = False
        self._inflight: set[asyncio.Task] = set()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._halt = False
            label = f"route-{self.route_id}" if self.route_id is not None else str(self.dst_channel_id)
            self._task = asyncio.create_task(self._run(), name=f"delivery-{label}")

    def wake(self) -> None:
        self._wake.set()

    async def stop(self) -> None:
        self._stopping = True
        self._wake.set()
        for task in list(self._inflight):
            task.cancel()
        if self._inflight:
            await asyncio.gather(*self._inflight, return_exceptions=True)
            self._inflight.clear()
        if self._task is not None:
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
            self._task = None

    async def _run(self) -> None:
        while not self._stopping and not self._halt:
            self._reap()
            # An account the operator paused keeps its queue untouched: no row is
            # claimed, so resuming continues exactly where it stopped.
            if getattr(self.runtime, "paused", False):
                await self._nap(2.0)
                continue
            # FloodWait is account wide: while it runs no destination may send.
            wait = self.runtime.throttled_for()
            if wait > 0:
                await self._nap(min(wait, 5.0))
                continue
            # Per account: a Premium account may run more threads than a free one.
            limit = max(
                1,
                int(
                    getattr(self.runtime, "thread_slots", 0)
                    or getattr(self.runtime.settings, "thread_concurrency", 1)
                    or 1
                ),
            )
            if len(self._inflight) >= limit:
                await self._settle()
                continue
            # A plain post keeps its place in the channel: while threads are running it
            # is not claimed yet, because a claimed row sits in "sending" and would be
            # invisible to the loop. Look at the head first, then decide.
            if self._inflight and await self._head_is_thread() is False:
                await self._settle(timeout=None)
                continue
            try:
                claimed = await self._claim()
            except asyncio.CancelledError:
                raise
            except Exception:  # never let the loop die
                log.exception("claim failed for destination %s", self.dst_channel_id)
                await self._nap(5.0)
                continue
            if claimed is None:
                await self._nap(2.0, wake=True)
                continue
            # One comment thread can run for hours (dozens of albums, a 3 GB video).
            # Sending it inside the claim loop made every younger post of the rule
            # wait behind it, which is how two threads held up sixty deliveries. Each
            # thread keeps its own strict order; what is allowed now is for a second
            # thread to make progress while the first is still uploading.
            if limit > 1 and self._is_thread(claimed):
                task = asyncio.create_task(
                    self._handle(claimed), name=f"delivery-thread-{claimed['deliveries'][0].id}"
                )
                self._inflight.add(task)
                continue
            await self._handle(claimed)

    async def _head_is_thread(self) -> bool | None:
        """Is the next claimable row a comment thread? None when there is nothing due."""
        async with self.db.read() as session:
            head = (
                await session.scalars(
                    select(Delivery)
                    .where(
                        *self._scope(),
                        Delivery.status == D_PENDING,
                        Delivery.next_attempt_at <= now(),
                    )
                    .order_by(*_queue_order())
                    .limit(1)
                )
            ).first()
        return None if head is None else bool(head.thread_json)

    def _reap(self) -> None:
        for task in [item for item in self._inflight if item.done()]:
            self._inflight.discard(task)
            with suppress(Exception):
                task.exception()

    async def _settle(self, timeout: float | None = 1.0) -> None:
        """Wait for one running thread to finish (a short nap when nothing does)."""
        if not self._inflight:
            return
        await asyncio.wait(self._inflight, timeout=timeout, return_when=asyncio.FIRST_COMPLETED)

    async def _nap(self, seconds: float, *, wake: bool = False) -> None:
        try:
            if wake:
                await asyncio.wait_for(self._wake.wait(), timeout=seconds)
                self._wake.clear()
            else:
                await asyncio.sleep(seconds)
        except asyncio.TimeoutError:
            pass

    @staticmethod
    def _is_thread(claimed: dict[str, Any]) -> bool:
        return any(row.thread_json for row in claimed["deliveries"])

    async def _handle(self, claimed: dict[str, Any]) -> None:
        """Process one claim, turning every way it can go into a recorded outcome."""
        rows = claimed.get("deliveries") or []
        head = rows[0] if rows else None
        began = time.monotonic()
        route_token = delivery_token = None
        if head is not None:
            # Bytes are attributed while they move: the sender only knows the account,
            # the context tells it which rule and which delivery asked for them.
            route_token = traffic.CURRENT_ROUTE.set(int(head.route_id))
            delivery_token = traffic.CURRENT_DELIVERY.set(int(head.id))
        try:
            await self._process(claimed)
        except asyncio.CancelledError:
            await self._release(claimed)
            raise
        except SendFailure as failure:
            await self._fail(claimed, failure)
        except Exception as exc:
            log.exception("delivery crashed")
            await self._fail(claimed, SendFailure("UNKNOWN", str(exc)))
        finally:
            if delivery_token is not None:
                traffic.CURRENT_DELIVERY.reset(delivery_token)
            if route_token is not None:
                traffic.CURRENT_ROUTE.reset(route_token)
        # Charged after the row is settled: the numbers belong to the row, but the
        # clock belongs to this attempt, and a retry starts a fresh one.
        await self._charge(rows, time.monotonic() - began)

    def _note_tail(self, channel_id: int, message_id: int) -> None:
        """Remember the last message this process put into a channel."""
        seen = getattr(self.runtime, "last_sent", None)
        if seen is None or not message_id:
            return
        if message_id > int(seen.get(channel_id, 0) or 0):
            seen[channel_id] = int(message_id)

    async def _charge(self, rows: list[Delivery], seconds: float) -> None:
        """Add the wall-clock time this attempt actually spent to each row."""
        spent = int(max(0.0, seconds) * 1000)
        if not rows or spent <= 0:
            return
        async with self.db.write() as session:
            for delivery in rows:
                row = await session.get(Delivery, delivery.id)
                if row is None:
                    continue
                row.busy_ms = int(row.busy_ms or 0) + spent
                session.add(row)

    async def _wait_turn(self, lock: asyncio.Lock, rows: list[Delivery]) -> None:
        """Take a channel's turn, checking in while another thread still holds it."""
        while True:
            try:
                await asyncio.wait_for(lock.acquire(), timeout=TURN_HEARTBEAT)
                return
            except TimeoutError:
                await self._touch(rows)

    async def _touch(self, rows: list[Delivery]) -> None:
        """Refresh updated_at so a row waiting its turn is not read as a stuck send."""
        ids = [row.id for row in rows if row is not None]
        if not ids:
            return
        async with self.db.write() as session:
            await session.execute(update(Delivery).where(Delivery.id.in_(ids)).values(updated_at=now()))

    def _take_bytes(self, group: list[Delivery]) -> dict[int, tuple[int, int]]:
        """Bytes each row moved since the last settle, straight from the meter."""
        meter = getattr(self.runtime, "meter", None)
        moved: dict[int, tuple[int, int]] = {}
        if meter is None:
            return moved
        for delivery in group:
            down, up = meter.take_delivery(delivery.id)
            if down or up:
                moved[delivery.id] = (down, up)
        return moved

    def _scope(self) -> list:
        """Which rows this worker is responsible for."""
        if self.route_id is not None:
            return [Delivery.route_id == self.route_id]
        return [Delivery.dst_channel_id == self.dst_channel_id]

    async def _claim(self) -> dict[str, Any] | None:
        async with self.db.write() as session:
            head = (
                await session.scalars(
                    select(Delivery)
                    .where(
                        *self._scope(),
                        Delivery.status == D_PENDING,
                        Delivery.next_attempt_at <= now(),
                    )
                    .order_by(*_queue_order())
                    .limit(1)
                )
            ).first()
            if head is None:
                return None

            group = [head]
            if head.grouped_id and not head.thread_json:
                siblings = (
                    await session.scalars(
                        select(Delivery)
                        .where(
                            *self._scope(),
                            Delivery.route_id == head.route_id,
                            Delivery.src_channel_id == head.src_channel_id,
                            Delivery.grouped_id == head.grouped_id,
                            Delivery.status == D_PENDING,
                        )
                        .order_by(Delivery.src_msg_id)
                        .limit(self.max_album)
                    )
                ).all()
                group = list(siblings) or [head]

            started = now()
            for delivery in group:
                delivery.status = D_SENDING
                # attempts counts *failures*, not claims: a container restart puts an
                # interrupted row back in the queue, and charging that to the retry
                # budget means a handful of deploys can permanently drop a thread that
                # was never broken (a 36-comment thread reached 6/8 without failing once).
                delivery.started_at = started
                # Written once: a retry must not reset the queue wait.
                if delivery.first_claim_at is None:
                    delivery.first_claim_at = started
                session.add(delivery)

            route = await session.get(Route, head.route_id)
            source = await session.get(Source, head.source_id) if head.source_id else None
            destination = await session.get(Destination, route.destination_id) if route else None
            if route is None or destination is None:
                for delivery in group:
                    delivery.status = D_FAILED
                    delivery.error = "route or destination was deleted"
                return None
            return {
                "deliveries": group,
                "route": route,
                "source": source,
                "destination": destination,
            }

    async def _process(self, claimed: dict[str, Any]) -> None:
        group: list[Delivery] = claimed["deliveries"]
        route: Route = claimed["route"]
        source: Source | None = claimed["source"]
        destination: Destination = claimed["destination"]
        client = self.runtime.client
        if client is None or source is None:
            await self._fail(claimed, SendFailure("OFFLINE", "account is not connected", retryable=True))
            return

        thread = next((dict(row.thread_json) for row in group if row.thread_json), None)
        if thread is not None:
            await self._process_thread(claimed, thread)
            return

        peer = types.InputPeerChannel(channel_id=source.channel_id, access_hash=source.access_hash or 0)
        ids = [d.src_msg_id for d in group]
        # One history request per delivery, and a backfill queues them by the hundred:
        # take the account's pacing slot first so the queue cannot arrive as a burst.
        pace = getattr(self.runtime, "pace_history", None)
        if pace is not None:
            await pace()
        messages = await client.get_messages(peer, ids=ids)
        messages = [m for m in (messages or []) if m is not None]
        messages.sort(key=lambda m: m.id)
        if not messages:
            await self._finish(group, D_SKIPPED, error="source message no longer exists")
            return

        root = _root_message(messages)
        # A rule can be tightened while a post sits in the queue. Re-apply the text
        # filter and the advert filter here, not only at ingest: a keyword, a regex or
        # an ad rule added after enqueue must reach the rows already waiting.
        text_reason = text_filter_reason(root, route.filter_json)
        if text_reason:
            await self._finish(group, D_SKIPPED, error=f"FILTERED: {text_reason}")
            log.info(
                "route %s: %s queued message(s) no longer pass the text filter (%s)",
                route.id, len(group), text_reason,
            )
            return
        if spam.enabled(route.filter_json, bool(getattr(self.runtime.settings, "ad_filter", True))):
            verdict = spam.classify(
                getattr(root, "message", "") or "",
                entities=getattr(root, "entities", None) or [],
                kind=media_kind(root),
                off=spam.off_rules(route.filter_json),
                allow=spam.allow_domains(route.filter_json),
            )
            if verdict.blocked_at(spam.threshold(route.filter_json)):
                await self._finish(group, D_SKIPPED, error=f"AD: {verdict.label}")
                log.info(
                    "route %s: %s queued message(s) are advertising (%s)",
                    route.id, len(group), verdict.label,
                )
                return

        # Honour the video floor here too, or a 720p clip queued before the floor was
        # set would still land in a channel that now only takes 1080p.
        post_reason = post_video_reason(messages, route.filter_json)
        if post_reason:
            # The post is one unit: its caption lives on the cover photo, so sending the
            # surviving items would post the text of a film that never arrives. Skipping
            # the whole group also keeps the album out of the channel as one decision.
            await self._finish(group, D_SKIPPED, error=f"FILTERED: {post_reason}")
            log.info(
                "route %s: %s queued message(s) belong to a post with no video above the quality floor (%s)",
                route.id, len(group), post_reason,
            )
            return
        mirrors = mirrors_media(route, bool(getattr(source, "noforwards", False)))
        below = {
            m.id: reason
            for m in messages
            if (reason := video_skip_reason(m, route.filter_json, mirrors=mirrors))
        }
        if below:
            dropped = [row for row in group if row.src_msg_id in below]
            if dropped:
                reason = below[dropped[0].src_msg_id]
                await self._finish(dropped, D_SKIPPED, error=f"FILTERED: {reason}")
                log.info(
                    "route %s: %s queued video(s) did not pass the video filter and were not sent (%s)",
                    route.id, len(dropped), reason,
                )
            messages = [m for m in messages if m.id not in below]
            # Everything below works on the survivors: finishing the whole group as
            # sent would overwrite the rows we just recorded as skipped.
            group = [row for row in group if row.src_msg_id not in below]
            claimed["deliveries"] = group
            if not messages:
                return

        # Media type and size can be tightened while a post waits as well. The video
        # rules above already ran; this second pass covers the rest of the item filter.
        extra = {
            m.id: reason
            for m in messages
            if (reason := item_filter_reason(
                m, route.filter_json, mirrors=mirrors, include_video=False
            ))
        }
        if extra:
            dropped = [row for row in group if row.src_msg_id in extra]
            if dropped:
                reason = extra[dropped[0].src_msg_id]
                await self._finish(dropped, D_SKIPPED, error=f"FILTERED: {reason}")
                log.info(
                    "route %s: %s queued message(s) no longer pass the media filter (%s)",
                    route.id, len(dropped), reason,
                )
            messages = [m for m in messages if m.id not in extra]
            group = [row for row in group if row.src_msg_id not in extra]
            claimed["deliveries"] = group
            if not messages:
                return

        await self.runtime.limiter.acquire(destination.channel_id)
        semaphore = getattr(self.runtime, "send_semaphore", None)
        base_timeout = float(getattr(self.runtime.settings, "send_timeout", 0) or 0) or None
        # Re-uploading an album means downloading and uploading every item, so the
        # budget grows with the group instead of failing a healthy transfer.
        timeout = None if base_timeout is None else min(base_timeout + 600.0 * (len(group) - 1), 14400.0)
        # A route that mirrors comment threads also queues plain posts for the ones that
        # collected no comments. They must not slip into the middle of a thread that is
        # still going into the same channel, so they take the same turn.
        turn = getattr(self.runtime, "thread_turn", None)
        lock = turn(destination.channel_id) if (turn is not None and route.include_comments) else None
        if lock is not None:
            await self._wait_turn(lock, group)
        try:
            if semaphore is None:
                sent = await asyncio.wait_for(self._send(route, source, destination, messages), timeout)
            else:
                async with semaphore:
                    sent = await asyncio.wait_for(self._send(route, source, destination, messages), timeout)
        except TimeoutError:
            # A stalled upload would otherwise block this destination's queue forever.
            await self._fail(
                claimed,
                SendFailure("TIMEOUT", f"send exceeded {int(timeout)}s (slow or stalled transfer)", retryable=True),
            )
            return
        finally:
            if lock is not None:
                lock.release()
        strategy = self.runtime.sender.last_strategy or route.mode
        await self._finish(group, D_SENT, dst_msg_ids=sent, strategy=strategy)
        log.info("delivered %s message(s) to %s via %s", len(messages), destination.title, strategy)
        self.runtime.bus.publish(
            {
                "type": "delivered",
                "account_id": self.runtime.account_id,
                "destination": destination.title,
                "destination_id": destination.channel_id,
                "count": len(messages),
                "strategy": strategy,
            }
        )

    async def _process_thread(self, claimed: dict[str, Any], thread: dict) -> None:
        """Send a whole post with its comment thread, in order, as one unit."""
        group: list[Delivery] = claimed["deliveries"]
        route: Route = claimed["route"]
        source: Source = claimed["source"]
        destination: Destination = claimed["destination"]
        delivery = group[0]
        # The counter kept in thread_json only sees parts that went out. A retry downloads
        # again what a failed attempt had already fetched -- thread 3116 counted 14.55 GB
        # against a real 19.89 GB -- so the budget starts from the row's own traffic total
        # whenever that is larger. Otherwise a post interrupted three times spends three
        # allowances.
        wire = int(getattr(delivery, "down_bytes", 0) or 0)
        if wire > int(thread.get("bytes") or 0):
            thread["bytes"] = wire
        # A second look only keeps the order while this post is still the last thing in
        # the channel. Once another post has gone out, appending the late comments puts
        # them behind a stranger's post -- exactly what the channel turn exists to stop.
        # The post itself is already delivered, so dropping the look loses only the
        # handful of comments that arrived after the gallery had gone quiet.
        if thread.get("posted") and int(thread.get("checks") or 0) >= 1:
            tail = (getattr(self.runtime, "last_sent", None) or {}).get(destination.channel_id) or 0
            own = max((int(value) for value in (delivery.dst_msg_ids or [])), default=0)
            if tail and own and tail > own:
                await self._finish(group, D_SENT)
                log.info(
                    "thread %s: another post reached %s first, so its late comments stay out",
                    thread.get("root"),
                    destination.title,
                )
                return
        semaphore = getattr(self.runtime, "send_semaphore", None)
        # A thread is not one send but a queue of them: the post, then however many
        # comment albums the channel collected, each one possibly a video. A fixed
        # wall-clock budget therefore fails the wrong thing -- one 30-batch thread on
        # a slow account was killed after every hour, resumed from the batch it had
        # reached, and killed again, so the rule delivered nothing for a day while
        # eight posts queued up behind it. What needs a limit is a transfer that
        # stopped moving, so the budget is "no progress for N seconds".
        stall = float(getattr(self.runtime.settings, "thread_stall_timeout", 0) or 0)
        progress_at = [time.monotonic()]

        async def remember(
            done: int, batch: list[Any], is_post: bool, ids: list[int] | None = None
        ) -> None:
            ids = list(ids or [])
            progress_at[0] = time.monotonic()
            async with self.db.write() as session:
                row = await session.get(Delivery, delivery.id)
                if row is None:
                    return
                data = dict(row.thread_json or {})
                data["done"] = done
                # The byte budget lives with the cursor: a post that already mirrored
                # its allowance must not get a fresh one after a restart.
                if isinstance(thread, dict) and "bytes" in thread:
                    data["bytes"] = int(thread["bytes"])
                # Whether the gallery had stopped growing when this pass read it. Without
                # this the flag lives only in memory and the recheck is scheduled anyway
                # (remote: 0 of 11 threads carried it, 6 second looks still queued).
                if isinstance(thread, dict) and "settled" in thread:
                    data["settled"] = bool(thread["settled"])
                # The cursor a retry resumes from: the post is a boolean, the comments
                # are "everything up to this id went out". Counting batches instead
                # loses comments whenever a late reply repacks the boundaries.
                if is_post:
                    data["posted"] = True
                else:
                    # A comment batch means the post is behind us (or there was none).
                    data.setdefault("posted", True)
                    if batch:
                        data["upto"] = max(int(message.id) for message in batch)
                row.thread_json = data
                # Record the ids the moment a batch lands, not when the whole thread is
                # done. An interrupted thread resumes from its cursor and never re-sends
                # what already went out, so waiting until the end loses those ids for
                # good -- the audit then reports messages the channel holds and the
                # ledger does not.
                if ids:
                    known = {int(value) for value in (row.dst_msg_ids or [])}
                    known.update(int(value) for value in ids)
                    row.dst_msg_ids = sorted(known)
                    self._note_tail(destination.channel_id, max(int(value) for value in ids))
                # A batch that actually went out is proof the row is not stuck: whatever
                # transient failures it collected earlier are spent, not a countdown to
                # dropping the rest of a thread that is demonstrably making progress.
                row.attempts = 0
                delivery.attempts = 0
                session.add(row)

        async def run() -> list[int]:
            return await self.runtime.sender.send_thread(
                mode=route.mode,
                auto_reupload=route.auto_reupload,
                transform_json=route.transform_json,
                source=source,
                destination=destination,
                thread=thread,
                filter_json=route.filter_json,
                attribution=route.attribution,
                on_chunk=remember,
            )

        def owner_progress() -> float:
            """Last time a byte moved for this delivery (not for the whole account)."""
            seen = getattr(self.runtime, "thread_progress", None) or {}
            return float(seen.get(delivery.id, 0.0))

        tick = WATCHDOG_TICK if stall <= 0 else max(0.05, min(WATCHDOG_TICK, stall / 4))

        async def watched() -> list[int]:
            """Run the thread, cancelling it only once it has stopped moving."""
            task = asyncio.create_task(run())
            try:
                while True:
                    finished, _ = await asyncio.wait({task}, timeout=tick)
                    if task in finished:
                        return task.result()
                    if stall <= 0:
                        continue
                    # A batch finishing is progress, and so is a download or upload
                    # byte moving: one album can legitimately take twenty minutes.
                    # Only *this* delivery's transfers count -- the account may be busy
                    # with another rule while this thread is wedged.
                    moving = max(progress_at[0], owner_progress())
                    idle = time.monotonic() - moving
                    if idle > stall:
                        task.cancel()
                        with suppress(asyncio.CancelledError):
                            await task
                        raise TimeoutError(f"thread stalled for {int(idle)}s with no progress")
            finally:
                if not task.done():
                    task.cancel()

        # One thread at a time per destination: a thread is a queue of sends (the post,
        # then one album per ten comments), so two of them claimed for the same channel
        # interleaved and the post was no longer followed by its own comments.
        turn = getattr(self.runtime, "thread_turn", None)
        lock = turn(destination.channel_id) if turn is not None else None
        if lock is not None:
            if lock.locked():
                log.info(
                    "thread %s: waiting for the thread already going into %s",
                    thread.get("root"),
                    destination.title,
                )
            # Taken before the watchdog starts: a thread queued behind another moves no
            # bytes, and the watchdog would cancel it for being idle.
            await self._wait_turn(lock, group)

        # Tag every progress callback inside this task (and the stream tasks it
        # spawns) with this delivery, so the watchdog reads the right counter.
        token = THREAD_OWNER.set(delivery.id)
        try:
            if semaphore is None:
                sent = await watched()
            else:
                async with semaphore:
                    sent = await watched()
        except TimeoutError as exc:
            # Only a transfer that stopped moving gets here; retrying resumes the
            # thread from the batch it had already delivered.
            await self._fail(claimed, SendFailure("TIMEOUT", str(exc) or "thread stalled", retryable=True))
            return
        except SendFailure as failure:
            if failure.code == "FILTERED":
                # The post has no video above the floor any more and the comments held
                # nothing worth sending: a retry would read the same post again.
                await self._finish(group, D_SKIPPED, error=f"FILTERED: {failure.message}")
                log.info("thread %s: skipped, %s", thread.get("root"), failure.message)
                return
            if failure.code != "EMPTY":
                raise
            if int(thread.get("done") or 0) > 0:
                # The second look found the post gone; everything worth sending is out.
                await self._finish(group, D_SENT, strategy=self.runtime.sender.last_strategy or route.mode)
                log.info("thread %s: nothing new on the second look", thread.get("root"))
                return
            # The post and its whole thread were deleted upstream: retrying can never help.
            await self._finish(group, D_SKIPPED, error="source post and comments no longer exist")
            log.info("skipped thread %s: nothing left to send", thread.get("root"))
            return
        finally:
            THREAD_OWNER.reset(token)
            (getattr(self.runtime, "thread_progress", None) or {}).pop(delivery.id, None)
            if lock is not None:
                lock.release()
        strategy = self.runtime.sender.last_strategy or route.mode
        await self._finish(group, D_SENT, dst_msg_ids=sent, strategy=strategy)
        if not sent:
            # The second look found nothing new: the post is already in the channel.
            log.info("thread %s: no new media in the comments", thread.get("root"))
            return
        log.info(
            "delivered thread %s: %s message(s) to %s via %s",
            thread.get("root"),
            len(sent),
            destination.title,
            strategy,
        )
        self.runtime.bus.publish(
            {
                "type": "delivered",
                "account_id": self.runtime.account_id,
                "destination": destination.title,
                "destination_id": destination.channel_id,
                "count": len(sent),
                "strategy": strategy,
            }
        )
        await self._recheck_thread(delivery, thread)

    async def _recheck_thread(self, delivery: Delivery, thread: dict) -> bool:
        """Look at the thread one more time for media published after the first pass.

        Waiting before the first attempt covers the normal case (comments show up
        within minutes), but a gallery can keep growing for an hour. Re-opening the
        delivery lets send_thread resume from the batch it had already reached, so
        only the new albums go out; the row keeps its id, which means the second look
        is claimed before any younger post of the same rule and the order still holds.
        """
        delay = float(getattr(self.runtime.settings, "thread_recheck_seconds", 0) or 0)
        if delay <= 0 or int(thread.get("checks") or 0) >= 1:
            return False
        if thread.get("settled"):
            # The gallery had already been quiet for ten minutes when the first pass read
            # it, so a second look can only find nothing -- and if it did find something,
            # those comments would land behind whatever went out in the meantime instead
            # of behind their own post.
            return False
        async with self.db.write() as session:
            row = await session.get(Delivery, delivery.id)
            if row is None or row.status != D_SENT:
                return False
            data = dict(row.thread_json or {})
            data["checks"] = int(data.get("checks") or 0) + 1
            row.thread_json = data
            row.status = D_PENDING
            row.next_attempt_at = now() + timedelta(seconds=delay)
            session.add(row)
        log.info("thread %s: looking for late comments in %ds", thread.get("root"), int(delay))
        return True

    async def _send(self, route: Route, source: Source, destination: Destination, messages: list) -> list[int]:
        return await self.runtime.sender.send(
            mode=route.mode,
            auto_reupload=route.auto_reupload,
            transform_json=route.transform_json,
            source=source,
            destination=destination,
            messages=messages,
            attribution=route.attribution,
        )

    async def _finish(
        self,
        group: list[Delivery],
        status: str,
        *,
        error: str | None = None,
        dst_msg_ids: list[int] | None = None,
        strategy: str | None = None,
    ) -> None:
        moved = self._take_bytes(group)
        async with self.db.write() as session:
            for index, delivery in enumerate(group):
                row = await session.get(Delivery, delivery.id)
                if row is None:
                    continue
                row.status = status
                row.error = error
                down, up = moved.get(delivery.id, (0, 0))
                if down:
                    row.down_bytes = int(row.down_bytes or 0) + down
                if up:
                    row.up_bytes = int(row.up_bytes or 0) + up
                if status == D_SENT:
                    row.sent_at = now()
                    if strategy:
                        row.strategy = strategy
                    if dst_msg_ids:
                        # Albums come back as one id per source message, so each row keeps its own;
                        # anything else (merged or split sends) is recorded on every row of the group.
                        if len(dst_msg_ids) == len(group) and len(group) > 1:
                            fresh = [dst_msg_ids[index]]
                        else:
                            fresh = list(dst_msg_ids)
                        if row.thread_json:
                            # A thread writes its ids batch by batch (remember()); the send
                            # that finishes it only knows the ids of its own pass, so the
                            # two sets are merged rather than replaced.
                            known = {int(value) for value in (row.dst_msg_ids or [])}
                            known.update(int(value) for value in fresh)
                            row.dst_msg_ids = sorted(known)
                        else:
                            row.dst_msg_ids = fresh
            if status == D_SENT and group:
                if dst_msg_ids:
                    self._note_tail(group[0].dst_channel_id, max(int(value) for value in dst_msg_ids))
                route = await session.get(Route, group[0].route_id)
                if route is not None:
                    route.last_delivery_at = now()
                    route.paused_reason = None

    async def _fail(self, claimed: dict[str, Any], failure: SendFailure) -> None:
        group: list[Delivery] = claimed["deliveries"]
        route: Route = claimed["route"]
        destination: Destination = claimed["destination"]
        attempts = max(d.attempts for d in group) + 1
        limit = SHORT_ATTEMPTS.get(failure.code, self.runtime.settings.max_attempts)

        if failure.code == "SESSION_REVOKED":
            await self._finish(group, D_FAILED, error=f"{failure.code}: {failure.message}")
            await self.runtime.on_session_revoked(failure.message)
            return

        if failure.code == "PROTECTED":
            # A protected channel plus a rule that may not re-upload is a permanent
            # mismatch, not a transient error: record the decision instead of retrying.
            await self._finish(group, D_SKIPPED, error=f"{failure.code}: {failure.message}")
            log.info("skipped %s message(s) to %s: %s", len(group), destination.title, failure.message)
            return

        if failure.flood_seconds:
            delay = failure.flood_seconds
            status = D_PENDING
            self.runtime.limiter.penalise(destination.channel_id, delay)
            await self.runtime.note_flood(delay)
        elif failure.fatal or (attempts >= limit and failure.code not in ENDLESS_RETRY_CODES):
            delay = 0
            status = D_FAILED
        else:
            delay = BACKOFF_SECONDS[min(attempts - 1, len(BACKOFF_SECONDS) - 1)]
            status = D_PENDING

        paused = False
        async with self.db.write() as session:
            for delivery in group:
                row = await session.get(Delivery, delivery.id)
                if row is None:
                    continue
                row.status = status
                row.attempts = attempts
                row.error = f"{failure.code}: {failure.message}"[:2000]
                row.next_attempt_at = now() + timedelta(seconds=delay)
            if status == D_FAILED and failure.code in PAUSE_CODES:
                # Not a message that went wrong: the rule cannot post into this
                # destination at all. Parking the rule keeps the rest of the queue
                # pending instead of burning eight attempts each, and stops the UI
                # from saying "paused" while the worker keeps hammering the API.
                row = await session.get(Route, route.id)
                if row is not None:
                    row.paused_reason = f"{failure.code}: {failure.message}"[:500]
                    row.enabled = False
                    paused = True
        if paused:
            log.error("rule %s switched off: %s", route.id, failure.code)
            if self.route_id is not None:
                self._halt = True
        log.warning(
            "delivery to %s failed (%s), status=%s delay=%ss attempts=%s/%s",
            destination.title,
            failure.code,
            status,
            delay,
            attempts,
            limit,
        )
        self.runtime.bus.publish(
            {
                "type": "failed",
                "account_id": self.runtime.account_id,
                "destination": destination.title,
                "code": failure.code,
                "status": status,
                "retry_in": delay,
            }
        )

    async def _release(self, claimed: dict[str, Any]) -> None:
        """Put claimed rows back when the worker is cancelled mid-flight."""
        group = claimed["deliveries"]
        moved = self._take_bytes(group)
        async with self.db.write() as session:
            for delivery in group:
                row = await session.get(Delivery, delivery.id)
                if row is not None and row.status == D_SENDING:
                    row.status = D_PENDING
                    row.next_attempt_at = now()
                    down, up = moved.get(delivery.id, (0, 0))
                    if down:
                        row.down_bytes = int(row.down_bytes or 0) + down
                    if up:
                        row.up_bytes = int(row.up_bytes or 0) + up
