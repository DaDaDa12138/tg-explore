"""Warm the media of a new feed item in the background.

A channel can delete a message long before anyone asks for its picture, so the only
honest way to promise a downloadable original is to take it while the post is new.
The worker shares the account's download gate and pacer — it is a background chore,
not a second downloader competing with delivery.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any

from sqlalchemy import func, select
from telethon import errors

from app.db.models import RssFeed, RssItem, RssMedia
from app.obs import traffic
from app.rss import assets, capture

log = logging.getLogger(__name__)

WORKERS = 2
QUEUE_SIZE = 2000
#: A FloodWait is a request to come back later, not a failure: retry twice, then let
#: the on-demand path handle it if a reader ever asks.
RETRIES = 2


#: One warmer per process, reachable from the ingest path (which has no app object).
_WARMER: Warmer | None = None


def set_warmer(warmer: Warmer | None) -> None:
    global _WARMER
    _WARMER = warmer


def submit_items(account_id: int, route_id: int, feed: Any, items: list[Any]) -> None:
    """Queue new items for capture; a no-op when the warmer is off or absent."""
    warmer = _WARMER
    if warmer is not None:
        warmer.submit_items(account_id, route_id, feed, items)


class Warmer:
    def __init__(self, settings: Any, db: Any, runtimes: Any) -> None:
        self.settings = settings
        self.db = db
        self.runtimes = runtimes
        self._queue: asyncio.Queue[tuple[int, int, int, int, int]] = asyncio.Queue(maxsize=QUEUE_SIZE)
        self._tasks: list[asyncio.Task] = []
        # A retry task is created and forgotten; without a reference the garbage
        # collector may destroy it mid-sleep (a lesson this project already paid for).
        self._retries: set[asyncio.Task] = set()
        self._busy = 0
        self._closed = False

    # -- lifecycle ---------------------------------------------------------
    def start(self) -> None:
        # Always on, even with originals disabled: the small copy is the one thing a
        # reader must still see after the channel deletes the message.
        for index in range(WORKERS):
            self._tasks.append(asyncio.create_task(self._run(index), name=f"rss-warmer-{index}"))
        log.info("rss warmer: %s worker(s) started", len(self._tasks))

    async def stop(self) -> None:
        self._closed = True
        for task in self._tasks:
            task.cancel()
        for task in list(self._retries):
            task.cancel()
        for task in self._tasks:
            try:
                await task
            except asyncio.CancelledError:
                pass
            except Exception:  # shutdown must not raise
                log.debug("rss warmer stopped with an error", exc_info=True)
        self._tasks.clear()

    # -- queue -------------------------------------------------------------
    def submit(self, account_id: int, route_id: int, feed_id: int, item_id: int) -> None:
        if self._closed:
            return
        try:
            self._queue.put_nowait((int(account_id), int(route_id), int(feed_id), int(item_id), 0))
        except asyncio.QueueFull:
            log.debug("rss warmer: queue full, dropping item %s", item_id)

    def submit_items(self, account_id: int, route_id: int, feed: Any, items: list[Any]) -> None:
        for item in items:
            self.submit(account_id, route_id, feed.id, item.id)

    def pending(self) -> int:
        """Jobs not finished yet: queued plus the ones a worker is chewing on."""
        return self._queue.qsize() + self._busy

    # -- worker ------------------------------------------------------------
    async def _run(self, index: int) -> None:
        while True:
            job = await self._queue.get()
            self._busy += 1
            try:
                await self._one(*job)
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # a chore must never kill the worker
                log.info("rss warmer: item %s failed: %s", job[3], exc)
            finally:
                self._busy -= 1
                self._queue.task_done()

    async def _retry_later(
        self, account_id: int, route_id: int, feed_id: int, item_id: int, attempt: int, delay: float
    ) -> None:
        await asyncio.sleep(delay)
        if self._closed:
            return
        try:
            self._queue.put_nowait((int(account_id), int(route_id), int(feed_id), int(item_id), int(attempt)))
        except asyncio.QueueFull:
            log.debug("rss warmer: queue full, dropping retry of item %s", item_id)

    async def _one(self, account_id: int, route_id: int, feed_id: int, item_id: int, attempt: int) -> None:
        runtime = self.runtimes.get(account_id)
        if runtime is None or runtime.client is None or runtime.sender is None:
            return
        async with self.db.read() as session:
            item = await session.get(RssItem, item_id)
            feed = await session.get(RssFeed, feed_id)
            stored = int(
                await session.scalar(
                    select(func.coalesce(func.sum(RssMedia.size), 0)).where(RssMedia.variant == assets.ORIG)
                )
                or 0
            )
        if item is None or feed is None or item.feed_id != feed.id or not feed.enabled:
            return
        entries = item.media_json or []
        if not entries:
            return
        if stored > int(self.settings.rss_original_max_bytes):
            # The budget is spent; prune frees the oldest originals on its own schedule.
            log.debug("rss warmer: original budget reached (%s bytes), skipping item %s", stored, item_id)
            return

        marker = traffic.CURRENT_ROUTE.set(int(route_id))
        try:
            for index, entry in enumerate(entries):
                # Each attachment opens its own short write session: the download runs
                # outside it, so delivery inserts are never queued behind a 4 MB read.
                await capture.capture_attachment(
                    self.db,
                    runtime=runtime,
                    feed=feed,
                    item=item,
                    index=index,
                    entry=entry,
                    settings=self.settings,
                )
        except errors.FloodError as exc:
            seconds = float(getattr(exc, "seconds", 0) or 0)
            if attempt < RETRIES:
                log.info("rss warmer: Telegram asked for %ss, item %s will retry", seconds, item_id)
                task = asyncio.create_task(
                    self._retry_later(account_id, route_id, feed_id, item_id, attempt + 1, min(seconds + 1.0, 120.0))
                )
                self._retries.add(task)
                task.add_done_callback(self._retries.discard)
            else:
                log.info("rss warmer: item %s gave up after %ss of flood waits", item_id, seconds)
        finally:
            traffic.CURRENT_ROUTE.reset(marker)
