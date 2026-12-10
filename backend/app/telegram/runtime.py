"""Long-lived per-account runtime: updates, catch-up polling, workers."""
from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from sqlalchemy import select, update
from telethon import events
from telethon.sessions import StringSession
from telethon.tl import functions, types

from app.config import Settings
from app.db.maintenance import prune_once, sweep_temp
from app.db.models import (
    D_SENDING,
    JOB_CANCELLED,
    JOB_FAILED,
    JOB_FINISHED,
    JOB_RUNNING,
    PREMIUM_UPLOAD_BYTES,
    REGULAR_UPLOAD_BYTES,
    STATUS_FLOOD,
    STATUS_NEED_LOGIN,
    STATUS_OFFLINE,
    STATUS_ONLINE,
    Account,
    BackfillJob,
    Delivery,
    Destination,
    Folder,
    FolderSource,
    Route,
    RssFeed,
    RssFeedSource,
    Source,
)
from app.db.session import Database
from app.obs import backup as backup_store
from app.obs import logfilter
from app.obs.events import EventBus
from app.obs.traffic import TrafficMeter
from app.pipeline.deliver import Sender
from app.pipeline.ingest import Ingestor
from app.queue.ratelimit import RateLimiter
from app.queue.worker import DeliveryWorker, reset_stuck
from app.rss import retention as rss_retention
from app.security.crypto import SecretBox
from app.settings_store import effective_proxy
from app.telegram import reconcile, thumbs
from app.telegram.client import build_client
from app.telegram.errors import SESSION_DEAD_CODES, classify
from app.telegram.folders import can_post, fetch_folders, resolve_folder_channels, sync_folder
from app.telegram.pacing import RequestPacer
from app.telegram.progress import THREAD_OWNER
from app.utils import human_bytes, now, utc_iso

log = logging.getLogger(__name__)

#: How stale a destination's `last_synced_at` may get when nothing about it changed.
#: The scan itself runs every five minutes; rewriting an unchanged row every time is
#: pure bookkeeping on the single writer.
DESTINATION_STAMP_SECONDS = 3600.0


@dataclass(slots=True)
class SourceRef:
    """Lightweight, detached snapshot of a Source row used by the hot path."""

    id: int
    channel_id: int
    access_hash: int | None
    title: str
    username: str | None = None
    last_msg_id: int = 0
    # Newest message the channel is known to hold; lag is head_msg_id - last_msg_id.
    head_msg_id: int = 0
    noforwards: bool = False
    baselined: bool = False
    # Telegram's age-gate flag, kept for display only: an account with sensitive
    # content enabled still carries it on channels it reads fine.
    restricted: bool = False
    # Proved unreadable: a probe for the newest message came back empty while the
    # cursor was behind the head, so history requests cannot succeed either.
    unreadable: bool = False
    # Last poll that reached the server; drives the retry cadence of dead sources.
    last_synced_at: datetime | None = None
    # Some enabled rule or enabled feed actually reads this channel. Unused channels
    # still get polled, but only on the idle cadence: they have no reader to serve.
    used: bool = False
    # Monotonic stamp of the last round that polled it, so the window can tell which
    # idle channels are due without touching the database.
    polled_at: float = 0.0
    # Monotonic deadline until which this channel counts as busy: something arrived
    # from it recently, so a missed event there is the one worth catching quickly and
    # the round polls it every time instead of on the slow cadence.
    hot_until: float = 0.0


def _spread(source_id: int, base: float) -> float:
    """Stretch a cadence by up to a quarter either way, deterministically per channel.

    A whole folder is discovered in one sweep, so its channels are stamped in the same
    second and come due in the same second: account 1 was polled twelve at a time every
    fifteen minutes instead of three a minute, and twelve GetHistory in one round is the
    shape that earns a FloodWait. The offset is derived from the id rather than drawn at
    random so a reload does not reshuffle the schedule.
    """
    if base <= 0:
        return base
    step = (source_id * 2654435761) % 1000 / 1000.0
    return base * (0.75 + 0.5 * step)


@dataclass
class AccountRuntime:
    settings: Settings
    db: Database
    box: SecretBox
    bus: EventBus
    account_id: int
    # Decrypted proxy config shared by every account (None = direct connection).
    proxy: dict[str, Any] | None = None
    # Shared byte meter: one instance per process, so every account reports into the
    # same hourly buckets and one flush writes them all.
    meter: Any = None

    client: Any = None
    sender: Sender | None = None
    ingestor: Ingestor | None = None
    limiter: RateLimiter = field(default_factory=RateLimiter)
    # Caps how many sends run at once for this account, across all destinations.
    send_semaphore: asyncio.Semaphore | None = None
    # How wide that cap is, and how many comment threads one of this account's rules
    # may run at once (see Settings.concurrency_profile). Per account on purpose:
    # Telegram meters accounts separately, so Premium's wider budget is its own.
    send_slots: int = 0
    thread_slots: int = 0
    sources: dict[int, SourceRef] = field(default_factory=dict)
    # One worker per rule (keyed by Route.id): a heavy rule must not block a light one.
    workers: dict[int, DeliveryWorker] = field(default_factory=dict)
    _albums: dict[tuple[int, int], list] = field(default_factory=dict)
    _tasks: list[asyncio.Task] = field(default_factory=list)
    # Album flush tasks are short lived; keeping a strong reference stops the loop
    # from garbage collecting them mid-flight (asyncio only keeps weak refs).
    _bg: set[asyncio.Task] = field(default_factory=set)
    _started: bool = False
    # Telegram's FloodWait is per account, not per destination: while it runs every
    # worker of this account has to stand down, otherwise each destination keeps
    # poking the API and the penalty grows.
    flood_until: datetime | None = None
    # History reads have a window of their own. A flooded GetHistory says nothing
    # about the transfer budget, yet it used to park the whole account: measured
    # over eight hours, catch-up collected 61 of 89 FloodWaits and each one stopped
    # downloads and uploads for ~20 s. Kept in memory on purpose -- it is a short
    # window and a restart should not inherit it as a block on starting up.
    history_until: datetime | None = None
    # Paces GetHistory. The account pacer is sized for transfers (64 req/s on a
    # Premium account) and a sixty-source round used to arrive on it as one burst.
    history_pacer: RequestPacer | None = None
    last_event_at: datetime | None = None
    # Proof of life that does not depend on the channels being busy: the watchdog
    # asks the API who we are every ten minutes, which is exactly the probe that
    # fails when a session has been revoked.
    last_heartbeat_at: datetime | None = None
    _watchdog_failures: int = 0
    _last_me_check: datetime | None = None
    # Per-file ceiling of this account; refreshed from get_me() (Premium = 4 GB).
    max_upload_bytes: int = REGULAR_UPLOAD_BYTES
    # Premium accounts are not throttled like free ones, so they get a wider
    # transfer budget (see Settings.transfer_profile). Learned from get_me().
    is_premium: bool = False
    # Whether age-gated channels are visible to this account. None until the first
    # lookup; not part of get_me(), so it has its own request.
    sensitive_enabled: bool | None = None
    # Operator switch (see Account.paused). Checked by every worker before it claims
    # a row and by the catch-up loop before it asks Telegram for anything.
    paused: bool = False
    # Thumbnail fetches are display work, not delivery work: one at a time per
    # account keeps them from competing with a real upload for the same quota.
    thumb_gate: asyncio.Semaphore | None = None
    # Source ids polled this round that found nothing new. They are written in one
    # statement at the end of the round instead of one transaction each.
    _touched: list[int] = field(default_factory=list)
    # Monotonic timestamp of the last download/upload byte the sender reported.
    # A comment thread is one queue of albums, so its watchdog asks this instead
    # of a wall clock: a thread is only "stuck" when nothing is moving at all.
    last_transfer_at: float = 0.0
    # Same stamp, but keyed by the delivery that owns the transfer. The account-wide
    # number is not enough on its own: three workers share one sender, so a thread
    # that hung while a neighbour kept uploading would look alive forever.
    thread_progress: dict[int, float] = field(default_factory=dict)
    # The turn to post one whole thread into a channel, keyed by destination. A thread
    # is a queue of sends -- the post, then one album per ten comments -- so two of them
    # for the same channel interleaved: 43 of the last 300 threads had another post's
    # messages inside their own id range. Different destinations never share a lock, so
    # separate rules still run side by side.
    thread_turns: dict[int, asyncio.Lock] = field(default_factory=dict)
    # Last message id this process put into a channel. A late look at a thread compares
    # its own tail against this to tell "still the last post" from "somebody else's post
    # went out after it".
    last_sent: dict[int, int] = field(default_factory=dict)

    def __post_init__(self) -> None:
        # Built here rather than in start(): the catch-up loop and its tests both use
        # it, and a pacer that only exists after a live login is a trap.
        ceiling = max(float(getattr(self.settings, "catchup_rate", 8.0) or 8.0), 1.0)
        self.history_pacer = RequestPacer(
            ceiling, floor=min(2.0, ceiling / 2), label=f"history {self.account_id}"
        )

    @property
    def media_dir(self) -> Path:
        """Per-account temp directory.

        Accounts must never share one: the start-up sweep of a second account would
        delete the video the first one is uploading at that very moment.
        """
        return self.settings.media_dir / str(self.account_id)

    # -- lifecycle ---------------------------------------------------------
    async def start(self) -> None:
        if self._started:
            return
        # A lock left behind by a cancelled send would park every later post for this
        # channel behind a holder that no longer exists.
        self.thread_turns.clear()
        self.last_sent.clear()
        account = await self._load_account()
        if account is None or not account.session_enc:
            raise RuntimeError("account has no stored session; log in again")
        # A restart in the middle of a FloodWait must not lift the penalty: the
        # server still counts it, so keep waiting instead of hammering the API.
        if account.flood_until is not None and account.flood_until > now():
            self.flood_until = account.flood_until
        self.paused = bool(account.paused)
        try:
            session_string = self.box.decrypt(account.session_enc)
        except ValueError as exc:
            await self._set_status(STATUS_NEED_LOGIN, str(exc))
            raise RuntimeError(str(exc)) from exc

        client = build_client(
            api_id=self.settings.telegram_api_id,
            api_hash=self.settings.telegram_api_hash,
            session=StringSession(session_string),
            device_model=self.settings.telegram_device_model,
            system_version=self.settings.telegram_system_version,
            # The runtime's _catchup_loop is the only catch-up path: Telethon's own
            # catch-up would issue getChannelDifference for every channel at once.
            catch_up=False,
            proxy=self.proxy,
        )
        try:
            # Both calls talk to the server, and a key Telegram has already killed can
            # surface in either one (connect() fetches the config first). Mark the
            # account so the UI asks for a new login instead of leaving it "offline"
            # with a generic error.
            await client.connect()
            authorized = await client.is_user_authorized()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = classify(exc)
            try:
                await client.disconnect()
            except Exception:
                log.debug("disconnect after a failed start failed", exc_info=True)
            if error.code in SESSION_DEAD_CODES:
                await self._set_status(STATUS_NEED_LOGIN, error.message)
            raise RuntimeError(error.message) from exc
        if not authorized:
            await client.disconnect()
            await self._set_status(STATUS_NEED_LOGIN, "session is no longer authorized")
            raise RuntimeError("session is no longer authorized")

        self.client = client
        self.last_heartbeat_at = now()
        self._clean_temp()
        # Premium decides the upload ceiling, so read the profile before the first
        # transfer can start. A failure here must not stop the account.
        try:
            await self._refresh_profile()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("profile refresh failed for account %s: %s", self.account_id, exc)
        self.send_slots, self.thread_slots = self.settings.concurrency_profile(self.is_premium)
        self.send_semaphore = asyncio.Semaphore(self.send_slots)
        upload_streams, download_streams, download_gate = self.settings.transfer_profile(self.is_premium)
        self.sender = Sender(
            client,
            self.media_dir,
            on_progress=self._on_transfer_progress,
            upload_streams=upload_streams,
            download_streams=download_streams,
            download_gate=download_gate,
            download_depth=self.settings.download_pipeline_depth,
            stream_transfers=self.settings.stream_transfers,
            limiter=self.limiter,
            max_upload_bytes=self.max_upload_bytes,
            account_id=self.account_id,
            meter=self.meter,
            pace_history=self.pace_history,
            ad_filter=bool(getattr(self.settings, "ad_filter", True)),
        )
        self.ingestor = Ingestor(self.db, self.account_id, self.settings, self.bus)
        client.add_event_handler(self._on_new_message, events.NewMessage())
        client.add_event_handler(self._on_raw_update, events.Raw(types=[types.UpdateChannelTooLong]))

        await self.reload_sources()
        await self._start_workers()
        self._tasks.append(asyncio.create_task(self._catchup_loop(), name=f"catchup-{self.account_id}"))
        self._tasks.append(asyncio.create_task(self._folders_loop(), name=f"folders-{self.account_id}"))
        self._tasks.append(
            asyncio.create_task(self._destinations_loop(), name=f"destinations-{self.account_id}")
        )
        self._tasks.append(
            asyncio.create_task(self._audit_loop(), name=f"audit-{self.account_id}")
        )
        self._tasks.append(asyncio.create_task(self._flood_loop(), name=f"flood-{self.account_id}"))
        self._tasks.append(
            asyncio.create_task(self._watchdog_loop(), name=f"watchdog-{self.account_id}")
        )
        self._started = True
        # Do not claim to be online while a FloodWait from the previous process is
        # still running; the flood loop flips it back once the window is over.
        await self._set_status(STATUS_FLOOD if self.throttled_for() > 0 else STATUS_ONLINE)
        log.info("account %s runtime started (%s sources)", self.account_id, len(self.sources))
        self.bus.publish({"type": "account", "status": STATUS_ONLINE, "account_id": self.account_id})

    async def stop(self) -> None:
        self._started = False
        for task in self._tasks:
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        for task in list(self._bg):
            task.cancel()
        if self._bg:
            await asyncio.gather(*self._bg, return_exceptions=True)
        self._bg.clear()
        self._albums.clear()
        for worker in list(self.workers.values()):
            await worker.stop()
        self.workers.clear()
        if self.client is not None:
            try:
                await self.client.disconnect()
            except Exception:
                log.debug("disconnect failed", exc_info=True)
            self.client = None
        self.sources.clear()
        # A session that died needs a new login; stop() runs right after a failed
        # start() and must not paper over that with a generic "offline".
        if await self._current_status() != STATUS_NEED_LOGIN:
            await self._set_status(STATUS_OFFLINE)

    def _clean_temp(self) -> None:
        """Sweep temp files a previous process left behind.

        A restart in the middle of a re-upload leaves whole videos in the media
        directory. They are no longer dead weight: the delivery that was interrupted
        comes back as pending and resumes from them, so only what has been sitting
        there longer than the keep window is removed.
        """
        media_dir = self.media_dir
        # Every account writes into its own subtree; create it before the sweep so
        # the temp path has a home even on a fresh install.
        media_dir.mkdir(parents=True, exist_ok=True)
        removed = sweep_temp(media_dir, self.settings.media_keep_hours)
        if removed:
            log.info("removed %s stale temp files from %s", removed, media_dir)

    def _on_transfer_progress(self, label: str, percent: int, sent: int, total: int) -> None:
        """Surface download/upload progress so the UI can show a live bar."""
        stamp = time.monotonic()
        self.last_transfer_at = stamp
        owner = THREAD_OWNER.get()
        if owner is not None:
            self.thread_progress[owner] = stamp
            if len(self.thread_progress) > 256:
                stale = [key for key, seen in self.thread_progress.items() if stamp - seen > 3600]
                for key in stale:
                    self.thread_progress.pop(key, None)
        self.bus.publish(
            {
                "type": "progress",
                "account_id": self.account_id,
                "ts": utc_iso(now()),
                "label": label,
                "percent": percent,
                "sent": sent,
                "total": total,
            }
        )

    async def _load_account(self) -> Account | None:
        async with self.db.read() as session:
            return await session.get(Account, self.account_id)

    async def _set_status(self, status: str, error: str | None = None) -> None:
        async with self.db.write() as session:
            account = await session.get(Account, self.account_id)
            if account is None:
                return
            account.status = status
            account.last_seen_at = now()
            if error is not None:
                account.last_error = error[:2000]

    def throttled_for(self) -> float:
        """Seconds the account still has to wait, 0 when it may send."""
        if self.flood_until is None:
            return 0.0
        return max(0.0, (self.flood_until - now()).total_seconds())

    def history_left(self) -> float:
        """Seconds the history path still has to wait, 0 when it may read."""
        if self.history_until is None:
            return 0.0
        return max(0.0, (self.history_until - now()).total_seconds())

    def note_history_flood(self, seconds: int) -> None:
        """Hold the history path only; transfers keep running.

        A GetHistory that comes back flooded is about the history endpoint, and the
        account row is what every worker checks before claiming a row: writing the
        window there is how one catch-up request used to stop a 15 MB/s upload. The
        catch-up loop reads this instead and skips its rounds until it expires.
        """
        seconds = max(int(seconds), 1)
        until = now() + timedelta(seconds=seconds)
        # Longest window wins: two sources can report at once.
        if self.history_until is None or until > self.history_until:
            self.history_until = until
        if self.history_pacer is not None:
            self.history_pacer.on_throttled()
        log.info("catch-up for account %s pauses %ss (history reads only)", self.account_id, seconds)

    async def note_flood(self, seconds: int) -> None:
        until = now() + timedelta(seconds=seconds)
        # Keep the longest running window: two workers can report at once and the
        # second one must not shorten the first one's penalty.
        if self.flood_until is None or until > self.flood_until:
            self.flood_until = until
        async with self.db.write() as session:
            account = await session.get(Account, self.account_id)
            if account is not None:
                account.flood_until = until
                account.status = STATUS_FLOOD
        self.bus.publish({"type": "flood", "seconds": seconds, "account_id": self.account_id})
        log.warning("account %s hit FloodWait for %ss", self.account_id, seconds)

    async def _flood_loop(self) -> None:
        """Clear the flood window so the account does not stay 'limited' forever."""
        while True:
            try:
                await asyncio.sleep(5)
                await self._clear_flood_window()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("flood loop error for account %s", self.account_id)
                await asyncio.sleep(10)

    async def _clear_flood_window(self) -> None:
        if self.flood_until is None or self.throttled_for() > 0:
            return
        self.flood_until = None
        async with self.db.write() as session:
            account = await session.get(Account, self.account_id)
            if account is None:
                return
            account.flood_until = None
            # A session that died during the wait must not be masked by the
            # recovery: only a genuinely limited account goes back online.
            if account.status == STATUS_FLOOD:
                account.status = STATUS_ONLINE
            resumed = account.status == STATUS_ONLINE
        log.info("account %s is out of the flood window", self.account_id)
        if resumed:
            self.bus.publish({"type": "account", "status": STATUS_ONLINE, "account_id": self.account_id})

    async def on_session_revoked(self, message: str) -> None:
        log.error("account %s session revoked: %s", self.account_id, message)
        await self._set_status(STATUS_NEED_LOGIN, message)
        self.bus.publish({"type": "account", "status": STATUS_NEED_LOGIN, "account_id": self.account_id})
        for worker in list(self.workers.values()):
            await worker.stop()
        self.workers.clear()

    async def _watchdog_loop(self) -> None:
        """Notice a silently dropped connection and a revoked session.

        Telethon reconnects on its own most of the time, but when it gives up the
        account keeps looking healthy in the UI and only the 60s catch-up saves us.
        """
        while True:
            try:
                await asyncio.sleep(30)
                await self._check_health()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("watchdog error for account %s", self.account_id)
                await asyncio.sleep(30)

    async def _refresh_profile(self) -> None:
        """Read our own profile: Premium doubles the per-file upload ceiling.

        Also the account heartbeat, and the only reliable way to notice a session
        that was revoked from another device. Raises on a fatal error so the caller
        can mark the account as needing a new login.
        """
        client = self.client
        if client is None:
            return
        me = await client.get_me()
        premium = bool(getattr(me, "premium", False))
        self.max_upload_bytes = PREMIUM_UPLOAD_BYTES if premium else REGULAR_UPLOAD_BYTES
        # Only rebuild the gate when the answer actually changed: the heartbeat runs
        # every ten minutes and a fresh semaphore on every beat is pure churn.
        changed = premium != self.is_premium
        self.is_premium = premium
        if self.sender is not None:
            self.sender.max_upload_bytes = self.max_upload_bytes
            if changed:
                self.sender.apply_profile(
                    *self.settings.transfer_profile(premium),
                    download_depth=self.settings.download_pipeline_depth,
                )
        if changed:
            # Same rule as the download gate: whoever holds a slot finishes and
            # releases into the old semaphore, while new work queues on the new one.
            self.send_slots, self.thread_slots = self.settings.concurrency_profile(premium)
            self.send_semaphore = asyncio.Semaphore(self.send_slots)
        self.last_heartbeat_at = now()
        async with self.db.write() as session:
            account = await session.get(Account, self.account_id)
            if account is None:
                return
            was_premium = bool(account.is_premium)
            account.is_premium = premium
            # Telethon's User has no premium_until in this layer, so only the flag is
            # known here; the column stays for a later fill from a richer request.
            account.premium_until = getattr(me, "premium_until", None)
            account.last_seen_at = now()
            if me.username:
                account.username = me.username
            if me.first_name:
                account.first_name = me.first_name
            if me.last_name:
                account.last_name = me.last_name
            if getattr(me, "id", None):
                account.tg_user_id = me.id
        if premium != was_premium:
            log.info(
                "account %s premium=%s, upload limit is now %s",
                self.account_id,
                premium,
                human_bytes(self.max_upload_bytes),
            )
        await self.refresh_sensitive()

    async def refresh_sensitive(self) -> bool | None:
        """Ask the account whether age-gated channels are visible to it.

        Telegram returns an empty history for a restricted channel until the
        account turns on "sensitive content", and the setting is not part of
        get_me(), so it needs its own request. Failures are not fatal: the value
        simply stays as it was.
        """
        client = self.client
        if client is None:
            return self.sensitive_enabled
        try:
            result = await client(functions.account.GetContentSettingsRequest())
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("content settings lookup failed for account %s: %s", self.account_id, exc)
            return self.sensitive_enabled
        enabled = bool(getattr(result, "sensitive_enabled", False))
        if enabled != self.sensitive_enabled and self.sensitive_enabled is not None:
            log.info("account %s sensitive content is now %s", self.account_id, enabled)
        self.sensitive_enabled = enabled
        return enabled

    async def enable_sensitive(self) -> dict[str, Any]:
        """Turn on sensitive content, then let the dead sources be probed again.

        The switch is a plausible cause of an unreadable channel but not a proven
        one — an account with it on still has 24 sources that answer with nothing —
        so this clears the "unreadable" proof instead of claiming a fix.
        """
        client = self.client
        if client is None:
            raise RuntimeError("account is not connected")
        await client(functions.account.SetContentSettingsRequest(sensitive_enabled=True))
        self.sensitive_enabled = True
        async with self.db.write() as session:
            result = await session.execute(
                update(Source)
                .where(Source.account_id == self.account_id, Source.unreadable.is_(True))
                .values(unreadable=False, last_error=None)
            )
        cleared = int(result.rowcount or 0)
        await self.reload_sources()
        log.info(
            "account %s enabled sensitive content; %s unreadable source(s) will be probed again",
            self.account_id,
            cleared,
        )
        return {"sensitive_enabled": True, "cleared": cleared}

    async def _check_health(self) -> None:
        client = self.client
        if client is None:
            return
        if not client.is_connected():
            try:
                await client.connect()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._watchdog_failures += 1
                log.warning(
                    "account %s reconnect failed (%s/%s): %s",
                    self.account_id,
                    self._watchdog_failures,
                    3,
                    exc,
                )
                if self._watchdog_failures >= 3:
                    await self._set_status(STATUS_OFFLINE, f"connection lost: {exc}")
                    self.bus.publish(
                        {"type": "account", "status": STATUS_OFFLINE, "account_id": self.account_id}
                    )
                return
        if self._watchdog_failures:
            log.info("account %s reconnected", self.account_id)
            self._watchdog_failures = 0
            # Whatever happened while the socket was down raised no event, so every
            # channel is due again: clear the stamps rather than sit out a cadence.
            for source in self.sources.values():
                source.polled_at = 0.0
            status = await self._current_status()
            if status in (STATUS_OFFLINE, STATUS_FLOOD) and self.throttled_for() == 0:
                await self._set_status(STATUS_ONLINE)
                self.bus.publish(
                    {"type": "account", "status": STATUS_ONLINE, "account_id": self.account_id}
                )
        # A revoked session still answers is_connected(), so ask the API itself
        # every ten minutes: it is one cheap request and it is the only way to see
        # a login that was terminated from another device.
        if self._last_me_check is not None and (now() - self._last_me_check).total_seconds() < 600:
            return
        self._last_me_check = now()
        try:
            await self._refresh_profile()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = classify(exc)
            if error.fatal:
                await self.on_session_revoked(error.message)
            else:
                log.debug("get_me probe failed for account %s: %s", self.account_id, error.message)

    async def _current_status(self) -> str | None:
        async with self.db.read() as session:
            account = await session.get(Account, self.account_id)
            return account.status if account is not None else None

    # -- sources & workers -------------------------------------------------
    async def reload_sources(self) -> None:
        async with self.db.read() as session:
            rows = (
                await session.scalars(
                    select(Source).where(Source.account_id == self.account_id, Source.enabled.is_(True))
                )
            ).all()
            used = await self._used_source_ids(session)
        clock = time.monotonic()
        self.sources = {
            row.channel_id: SourceRef(
                id=row.id,
                channel_id=row.channel_id,
                access_hash=row.access_hash,
                title=row.title,
                username=row.username,
                last_msg_id=row.last_msg_id or 0,
                head_msg_id=row.head_msg_id or 0,
                noforwards=row.noforwards,
                baselined=bool(row.baselined),
                restricted=bool(row.restricted),
                unreadable=bool(row.unreadable),
                last_synced_at=row.last_synced_at,
                used=row.id in used,
                # Keep the cadence state across a reload: editing one rule must not
                # make every quiet channel due again, nor cool down a channel that is
                # in the middle of producing (the dict is replaced only after this
                # comprehension has read the old one).
                polled_at=(
                    self.sources[row.channel_id].polled_at
                    if row.channel_id in self.sources
                    # A fresh start stamps the channels nobody reads, so the first
                    # sweep does not spend its whole budget on them: 454 sources all
                    # due at once is exactly the burst that earns a FloodWait, and
                    # 440 of them feed no rule and no feed. Channels something reads
                    # stay at zero so a restart catches up on what was missed.
                    else 0.0 if row.id in used else clock
                ),
                hot_until=self.sources[row.channel_id].hot_until if row.channel_id in self.sources else 0.0,
            )
            for row in rows
        }

    async def _used_source_ids(self, session) -> set[int]:
        """Source ids that something enabled actually reads.

        A rule either names one source or takes a folder; a feed follows channels
        directly. Everything else is dead weight in the catch-up window: account 2
        watches 454 channels, 440 of which are routed nowhere and read by nothing.
        """
        routes = (
            await session.execute(
                select(Route.source_id, Route.folder_id).where(
                    Route.account_id == self.account_id, Route.enabled.is_(True)
                )
            )
        ).all()
        used = {int(source_id) for source_id, _folder in routes if source_id}
        folders = {int(folder_id) for _source, folder_id in routes if folder_id}
        if folders:
            used.update(
                int(value)
                for value in (
                    await session.scalars(select(FolderSource.source_id).where(FolderSource.folder_id.in_(folders)))
                ).all()
            )
        used.update(
            int(value)
            for value in (
                await session.scalars(
                    select(RssFeedSource.source_id)
                    .join(RssFeed, RssFeed.id == RssFeedSource.feed_id)
                    .where(RssFeed.account_id == self.account_id, RssFeed.enabled.is_(True))
                )
            ).all()
        )
        return used

    async def _start_workers(self) -> None:
        # Only this account's rows: another account may be sending right now.
        await reset_stuck(self.db, self.account_id)
        async with self.db.read() as session:
            rows = (
                await session.scalars(
                    select(Route).where(Route.account_id == self.account_id, Route.enabled.is_(True))
                )
            ).all()
        for route in rows:
            self.ensure_worker(route.id, route.destination.channel_id)

    def ensure_worker(self, route_id: int, dst_channel_id: int) -> DeliveryWorker:
        """Start (or reuse) the worker draining one rule's queue."""
        worker = self.workers.get(route_id)
        if worker is None:
            worker = DeliveryWorker(
                self,
                dst_channel_id,
                max_album=self.settings.album_max_items,
                route_id=route_id,
            )
            self.workers[route_id] = worker
        else:
            # A rule can be rescoped onto another destination; the label follows.
            worker.dst_channel_id = dst_channel_id
        worker.start()
        return worker

    async def drop_worker(self, route_id: int) -> None:
        """Stop the worker of a deleted rule."""
        worker = self.workers.pop(route_id, None)
        if worker is not None:
            await worker.stop()

    def wake_workers(self) -> None:
        for worker in self.workers.values():
            worker.wake()

    # -- updates -----------------------------------------------------------
    async def _on_new_message(self, event) -> None:
        message = event.message
        self.last_event_at = now()
        if message is None or getattr(message, "out", False):
            return
        if getattr(message, "action", None) is not None:
            return
        peer = getattr(message, "peer_id", None)
        channel_id = getattr(peer, "channel_id", None)
        if channel_id is None:
            return
        source = self.sources.get(channel_id)
        if source is None:
            return
        grouped_id = getattr(message, "grouped_id", None)
        if grouped_id:
            key = (channel_id, grouped_id)
            bucket = self._albums.setdefault(key, [])
            bucket.append(message)
            if len(bucket) == 1:
                task = asyncio.create_task(self._flush_album(key), name=f"album-{key[0]}-{key[1]}")
                self._bg.add(task)
                task.add_done_callback(self._bg.discard)
            return
        await self._dispatch([message], source, "live")

    async def _flush_album(self, key: tuple[int, int]) -> None:
        try:
            await asyncio.sleep(self.settings.album_window)
        except asyncio.CancelledError:
            raise
        bucket = self._albums.pop(key, [])
        if not bucket:
            return
        bucket.sort(key=lambda m: m.id)
        source = self.sources.get(key[0])
        if source is None:
            return
        await self._dispatch(bucket, source, "live")

    async def _on_raw_update(self, update) -> None:
        channel_id = getattr(update, "channel_id", None)
        if channel_id is None:
            return
        source = self.sources.get(channel_id)
        if source is None:
            return
        log.info("UpdateChannelTooLong for %s, forcing catch-up", source.title)
        await self.catchup_source(source)

    # -- catch-up ----------------------------------------------------------
    async def _catchup_loop(self) -> None:
        interval = max(self.settings.catchup_interval, 5.0)
        while True:
            try:
                await asyncio.sleep(interval)
                if self.paused:
                    continue
                if not await self._await_history():
                    log.debug("catch-up skipped: history of account %s is still throttled", self.account_id)
                    continue
                if not await self._await_throttle():
                    # Catching up during a FloodWait would only extend it, so wait it
                    # out when it is short. A skipped round costs nothing now: nothing
                    # was stamped, so the same channels are due again next tick.
                    log.debug("catch-up skipped: account %s is still throttled", self.account_id)
                    continue
                await self._catchup_round()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("catch-up loop error")
                await asyncio.sleep(5)

    async def _await_throttle(self, limit: float = 45.0) -> bool:
        """Sleep out the account's flood window; False if it outlasts `limit`."""
        deadline = time.monotonic() + limit
        while True:
            left = self.throttled_for()
            if left <= 0:
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(min(left, 5.0))

    async def _await_history(self, limit: float = 45.0) -> bool:
        """Sleep out the history window; False if it outlasts `limit`."""
        deadline = time.monotonic() + limit
        while True:
            left = self.history_left()
            if left <= 0:
                return True
            if time.monotonic() >= deadline:
                return False
            await asyncio.sleep(min(left, 5.0))

    def thread_turn(self, channel_id: int) -> asyncio.Lock:
        """The turn that lets one thread post into a channel from start to finish.

        A comment thread is long: the post, then a batch of albums per ten comments.
        Three thread slots running against one destination put a stranger's message
        between a post and its own comments, which is what the channel showed: 43 of
        the last 300 threads had another post's ids inside their range. The lock is
        per destination, so rules pointing at different channels keep running in
        parallel -- what is serialised is one channel's own order.
        """
        key = int(channel_id or 0)
        lock = self.thread_turns.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self.thread_turns[key] = lock
        return lock

    async def pace_history(self) -> None:
        """Public door to the history budget, for readers outside the runtime.

        The RSS proxy resolves a message before it streams it, and a thumbnail lookup
        resolves one too: both are GetHistory calls and must not slip past the account's
        pacing just because they were triggered by a subscriber instead of the worker.
        """
        await self._pace()

    async def _pace(self) -> None:
        """Ask the history pacer for a slot before a history request.

        A round used to fire its whole window as a burst: sixty GetHistory calls
        in a couple of seconds, which is the exact shape that earns a FloodWait.
        It used to borrow the account's download pacer for this, which made a
        history burst compete with the transfers already streaming; history now
        has its own, much slower, pacer and cannot starve them.
        """
        if self.history_pacer is not None:
            await self.history_pacer.wait()

    def _history_clean(self) -> None:
        if self.history_pacer is not None:
            self.history_pacer.on_clean()

    async def _catchup_round(self) -> int:
        """Poll whatever is due, stopping the moment the account is throttled.

        Nothing is reserved for the next round: the window is rebuilt from the due
        set every time, so a FloodWait halfway through it costs nothing. The sources
        it never reached were not stamped as polled, which makes them the oldest and
        therefore the first ones the next round takes.
        """
        attempted = 0
        try:
            for source in self._catchup_window():
                if self.throttled_for() > 0:
                    log.debug("catch-up round stopped after %d source(s): account is throttled", attempted)
                    break
                source.polled_at = time.monotonic()
                await self.catchup_source(source)
                attempted += 1
        finally:
            await self.flush_touched()
        return attempted

    def _catchup_window(self) -> list[SourceRef]:
        """The sources that are due for a history request, longest-waiting first.

        One history request per source per minute is nothing for a dozen channels
        and a flood generator for five hundred: account 2 with 477 sources asked
        Telegram 477 times a minute and got a 28 s FloodWait every minute for it.
        Rounds are therefore bounded, and every channel carries its own cadence:

        * a channel a rule or a feed reads, and that produced something within
          `catchup_hot_window`, is due every round -- a missed event there is the
          one worth catching quickly;
        * a routed channel that has been quiet for longer waits `catchup_cold_interval`
          (a quarter of an hour). Measured on the live install, 45 of the 51 routed
          channels produce nothing most minutes, and every poll is a GetHistory;
        * a channel nothing reads is only kept warm for a rule that may come later,
          so it waits `catchup_idle_interval`.

        Ordering is (tier, last polled). That is a fair round-robin without a cursor:
        whoever has waited longest goes first, and a window smaller than the due set
        still visits everything, just over several rounds.
        """
        sources = sorted(self.sources.values(), key=lambda item: item.id)
        limit = int(self.settings.catchup_sources_per_round or 0)
        if limit <= 0:
            return sources
        clock = time.monotonic()
        cold = float(getattr(self.settings, "catchup_cold_interval", 900.0) or 0.0)
        idle = float(getattr(self.settings, "catchup_idle_interval", 3600.0) or 0.0)
        due: list[tuple[int, float, SourceRef]] = []
        for source in sources:
            # A source discovered in this process has never been polled. Its
            # stamp is 0, not "now minus one cadence": treating the monotonic
            # clock's absolute value as the wait made the first round depend on
            # host uptime (empty on a freshly booted CI runner).
            if source.polled_at <= 0:
                due.append((1 if source.used else 2, 0.0, source))
                continue
            waited = clock - source.polled_at
            if source.used and source.hot_until > clock:
                due.append((0, source.polled_at, source))
            elif source.used:
                if cold <= 0 or waited >= _spread(source.id, cold):
                    due.append((1, source.polled_at, source))
            elif idle <= 0 or waited >= _spread(source.id, idle):
                due.append((2, source.polled_at, source))
        due.sort(key=lambda item: (item[0], item[1]))
        return [source for _tier, _waited, source in due[:limit]]

    # -- folder membership -------------------------------------------------
    async def sync_folders(self) -> dict[str, int]:
        """Refresh folder membership so channels added later start flowing.

        New channels land in `sources` immediately; the catch-up loop then pulls
        whatever arrived while we were not watching them.
        """
        if self.client is None:
            return {"folders": 0, "added": 0}
        async with self.db.read() as session:
            folder_ids = list(
                (
                    await session.scalars(
                        select(Folder.folder_id).where(Folder.account_id == self.account_id)
                    )
                ).all()
            )
        if not folder_ids:
            return {"folders": 0, "added": 0}
        infos = {info.folder_id: info for info in await fetch_folders(self.client)}
        wanted = [infos[folder_id] for folder_id in folder_ids if folder_id in infos]
        tops: dict[int, int] = {}
        resolved = await resolve_folder_channels(self.client, wanted, tops)
        added = 0
        synced = 0
        baselined = 0
        async with self.db.write() as session:
            for info in wanted:
                summary = await sync_folder(
                    session,
                    self.account_id,
                    self.client,
                    info,
                    channels=resolved.get(info.folder_id, []),
                    tops=tops,
                )
                added += int(summary.get("added", 0))
                baselined += int(summary.get("baselined", 0))
                synced += 1
        if added:
            await self.reload_sources()
            log.info(
                "folder sync for account %s: %s folders, %s new channels, %s baselined",
                self.account_id,
                synced,
                added,
                baselined,
            )
            self.bus.publish(
                {"type": "folders", "account_id": self.account_id, "folders": synced, "added": added}
            )
        return {"folders": synced, "added": added}

    async def sync_destinations(self) -> dict[str, int]:
        """Re-discover every channel the account can post to.

        A channel created on another device (or a freshly promoted admin right)
        only exists in the dialog list, so we rescan it periodically and keep
        `destinations` in sync: new channels are registered, titles and post
        permissions are refreshed, and channels we can no longer write to are
        flagged instead of silently failing later.
        """
        if self.client is None:
            return {"added": 0, "updated": 0, "lost": 0}
        found: dict[int, types.Channel] = {}
        try:
            async for dialog in self.client.iter_dialogs(limit=None):
                entity = dialog.entity
                if isinstance(entity, types.Channel) and can_post(entity):
                    found[entity.id] = entity
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # One failed page aborts the whole walk, so the scan is worth retrying
            # soon: a channel created on the phone stays invisible until this
            # succeeds, and ten minutes of that is longer than it needs to be.
            log.warning("destination scan failed for account %s: %s", self.account_id, exc)
            return {"added": 0, "updated": 0, "lost": 0, "failed": 1}
        async with self.db.read() as session:
            existing = {
                row.channel_id: (row.dismissed, row.can_post)
                for row in (
                    await session.scalars(
                        select(Destination).where(Destination.account_id == self.account_id)
                    )
                ).all()
            }
        wanted = [cid for cid in found if not (cid in existing and existing[cid][0])]
        # Slow mode lives in ChannelFull, so new channels cost one extra request
        # each. Do that before taking the write lock.
        slowmodes: dict[int, int] = {}
        for channel_id in wanted:
            if channel_id not in existing:
                slowmodes[channel_id] = await self._slowmode_seconds(found[channel_id])
        added = updated = 0
        async with self.db.write() as session:
            for channel_id in wanted:
                channel = found[channel_id]
                values = {
                    "access_hash": getattr(channel, "access_hash", None),
                    "title": getattr(channel, "title", None) or str(channel_id),
                    "username": getattr(channel, "username", None),
                    "can_post": True,
                    "last_error": None,
                }
                row = await session.scalar(
                    select(Destination).where(
                        Destination.account_id == self.account_id,
                        Destination.channel_id == channel_id,
                    )
                )
                if row is None:
                    row = Destination(
                        account_id=self.account_id,
                        channel_id=channel_id,
                        slowmode_seconds=slowmodes.get(channel_id, 0),
                    )
                    session.add(row)
                    added += 1
                elif row.dismissed:
                    continue
                elif (
                    row.last_synced_at is not None
                    and (now() - row.last_synced_at).total_seconds() < DESTINATION_STAMP_SECONDS
                    and all(getattr(row, key) == value for key, value in values.items())
                ):
                    # Nothing about this channel changed since the last scan. Writing
                    # the row anyway meant 83 updates every five minutes (24k a day) on
                    # channels that had not moved, all of them through the single
                    # writer that the delivery queue is waiting on. The stamp is still
                    # refreshed once an hour so the UI shows a recent sync.
                    continue
                else:
                    updated += 1
                for key, value in values.items():
                    setattr(row, key, value)
                row.last_synced_at = now()
            lost = [cid for cid, (_dismissed, can) in existing.items() if can and cid not in found]
            for channel_id in lost:
                row = await session.scalar(
                    select(Destination).where(
                        Destination.account_id == self.account_id,
                        Destination.channel_id == channel_id,
                    )
                )
                if row is not None:
                    row.can_post = False
                    row.last_synced_at = now()
        if added or lost:
            log.info(
                "destination sync for account %s: %s channels, %s new, %s lost posting rights",
                self.account_id,
                len(found),
                added,
                len(lost),
            )
            self.bus.publish(
                {
                    "type": "destinations",
                    "account_id": self.account_id,
                    "total": len(found),
                    "added": added,
                    "lost": len(lost),
                }
            )
        return {"added": added, "updated": updated, "lost": len(lost), "total": len(found)}

    async def _slowmode_seconds(self, channel: types.Channel) -> int:
        if self.client is None:
            return 0
        try:
            full = await self.client(functions.channels.GetFullChannelRequest(channel=channel))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("slow mode lookup failed for channel %s: %s", channel.id, exc)
            return 0
        return int(getattr(full.full_chat, "slowmode_seconds", 0) or 0)

    async def _destinations_loop(self) -> None:
        interval = max(self.settings.destination_sync_interval, 60.0)
        # A restart fires a catch-up sweep of everything a rule reads; a full dialog
        # scan landing in the same second earned an 18s FloodWait, which freezes
        # transfers too (it is an account-level cooldown). Let the sweep settle, and
        # keep this scan away from the folder scan as well.
        await asyncio.sleep(min(30.0, interval / 2))
        while True:
            try:
                result = await self.sync_destinations()
                # A server-side hiccup (RpcCallFailError at 08:00 on 2026-11-01) is
                # not worth a full interval of blindness: try again in two minutes,
                # which is still far from the retry storm the failed walk caused.
                await asyncio.sleep(120.0 if result.get("failed") else interval)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("destination sync failed for account %s", self.account_id)
                await asyncio.sleep(60)

    async def _audit_loop(self) -> None:
        interval = max(float(self.settings.destination_audit_interval), 300.0)
        # Let the startup sweep and the dialog scans finish first: one GetMessages
        # per destination is cheap, but not in the same second as everything else.
        await asyncio.sleep(min(180.0, interval / 3))
        while True:
            try:
                await self.audit_destinations()
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("destination audit failed for account %s", self.account_id)
                await asyncio.sleep(120)

    async def audit_destinations(self) -> int:
        """Read every routed destination back and compare it with the ledger.

        One `GetMessages` per destination, and only for channels a live rule
        writes to: a channel nothing points at cannot drift from the ledger.
        """
        if self.client is None:
            return 0
        async with self.db.read() as session:
            rows = (
                await session.execute(
                    select(Destination.id, Destination.channel_id)
                    .join(Route, Route.destination_id == Destination.id)
                    .where(
                        Destination.account_id == self.account_id,
                        Destination.dismissed.is_(False),
                        Route.enabled.is_(True),
                    )
                    .distinct()
                )
            ).all()
            channels = [int(row.channel_id) for row in rows]
            busy: set[int] = set()
            if channels:
                busy = set(
                    (
                        await session.scalars(
                            select(Delivery.dst_channel_id)
                            .where(Delivery.status == D_SENDING, Delivery.dst_channel_id.in_(channels))
                            .distinct()
                        )
                    ).all()
                )
        done = 0
        for destination_id, channel_id in rows:
            # A send in flight has already put messages in the channel that the row
            # does not carry yet (ids are written when the part is settled). The audit
            # is told so it does not report them as unrecorded.
            in_flight = int(channel_id) in busy
            if self.throttled_for() > 0 or self.history_left() > 0:
                break
            try:
                async with self.db.read() as session:
                    row = await session.get(Destination, destination_id)
                    if row is None:
                        continue
                    channel_id = int(row.channel_id)
                    title = row.title
                    previous = dict(row.audit_json or {})
                # Same history pacer as the catch-up: eighty-three destinations
                # in one second is the shape that earns a FloodWait, and that
                # cooldown stops the transfers too.
                await self._pace()
                result = await reconcile.audit(
                    self.client, self.db, channel_id, previous, busy=in_flight
                )
                self._history_clean()
                async with self.db.write() as session:
                    row = await session.get(Destination, destination_id)
                    if row is not None:
                        row.audit_json = result
                        row.last_audit_at = now()
                reconcile.note(destination_id, title, result)
                done += 1
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                error = classify(exc)
                log.warning("audit of destination %s failed: %s", destination_id, error.message)
                if error.flood_seconds:
                    # GetMessages, not GetFile: hold the read path, not the transfers.
                    self.note_history_flood(error.flood_seconds)
                    break
        return done

    async def _folders_loop(self) -> None:
        interval = max(self.settings.folder_sync_interval, 60.0)
        # Same reason as the destination scan, and later still: it pages through the
        # dialog list twice (main + archive).
        await asyncio.sleep(min(60.0, interval / 2))
        while True:
            try:
                await self.sync_folders()
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("folder sync failed for account %s", self.account_id)
                await asyncio.sleep(60)

    async def catchup_source(self, source: SourceRef) -> int:
        if self.client is None or self.paused or self.throttled_for() > 0 or self.history_left() > 0:
            return 0
        # A source is only stamped once it is really going to be asked: stamping the
        # ones a throttled round skipped would hide them for a whole cadence.
        source.polled_at = time.monotonic()
        if source.unreadable and source.last_synced_at is not None:
            # Proved unreadable by an earlier probe, so every history request is
            # wasted: retry slowly instead of spending a window slot every round.
            # Telegram's own `restricted` flag is deliberately not used here — it is
            # set on 148 of account 2's 477 sources, 125 of which read fine.
            age = (now() - source.last_synced_at).total_seconds()
            if age < self.settings.catchup_unreadable_retry:
                return 0
        peer = types.InputPeerChannel(channel_id=source.channel_id, access_hash=source.access_hash or 0)
        if not source.baselined:
            # Freshly discovered channel: start from "now" instead of replaying the
            # whole history into the destination. Older content stays reachable via
            # the manual backfill endpoint.
            try:
                await self._pace()
                latest = await self.client.get_messages(peer, limit=1)
                self._history_clean()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                error = classify(exc)
                log.warning("baseline fetch failed for %s: %s", source.title, error.message)
                if error.flood_seconds:
                    self.note_history_flood(error.flood_seconds)
                await self._mark_source_error(source.id, error.message)
                return 0
            baseline = latest[0].id if latest else 0
            await self._set_cursor(source, baseline)
            log.info("source %s baselined at message %s (history not replayed)", source.title, baseline)
            return 0
        batch: list = []
        try:
            await self._pace()
            async for message in self.client.iter_messages(
                peer,
                min_id=source.last_msg_id,
                reverse=True,
                limit=self.settings.catchup_batch,
            ):
                batch.append(message)
                # Telethon pages history at 100 messages. Paying the pacer once per
                # source meant a 500-message backlog spent five requests under one
                # slot; pay per page instead.
                if len(batch) % 100 == 0:
                    await self._pace()
            self._history_clean()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = classify(exc)
            log.warning("catch-up failed for %s: %s", source.title, error.message)
            if error.flood_seconds:
                self.note_history_flood(error.flood_seconds)
            await self._mark_source_error(source.id, error.message)
            return 0
        if not batch:
            await self._probe_empty_batch(source, peer)
            return 0
        if source.unreadable:
            # It answered after all: whatever blocked it earlier is gone.
            await self._clear_unreadable(source)
        await self._dispatch(batch, source, "catchup")
        return len(batch)

    async def _probe_empty_batch(self, source: SourceRef, peer: Any) -> None:
        """Tell "quiet channel" apart from "cannot be read at all".

        A source whose cursor sits behind its head but that hands back no messages
        is the interesting case: either the messages in between were deleted, or
        Telegram refuses to show them (age gate, region block, a channel banned for
        breaking the rules). One `get_messages(limit=1)` separates the two, and it
        only runs when there is a gap, so a genuinely quiet channel never pays for it.
        """
        if source.head_msg_id <= source.last_msg_id:
            await self._touch_source(source)
            return
        try:
            await self._pace()
            latest = await self.client.get_messages(peer, limit=1)
            self._history_clean()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            error = classify(exc)
            if error.flood_seconds:
                self.note_history_flood(error.flood_seconds)
            await self._mark_source_error(source.id, error.message)
            return
        newest = latest[0].id if latest else 0
        if not newest:
            await self._mark_unreadable(source, "no messages", newest)
            return
        if newest > source.last_msg_id:
            # The newest message is readable but the range behind the cursor is not:
            # Telegram is refusing the history, not the channel. Never jump the
            # cursor over it — live updates still advance it, and a wrong jump would
            # skip messages that were only temporarily withheld.
            await self._mark_unreadable(source, "history unavailable", newest)
            return
        # The head we knew was stale (or the gap between the two was deleted).
        await self._mark_readable(source, newest)

    async def _mark_unreadable(self, source: SourceRef, reason: str, newest: int = 0) -> None:
        was_readable = not source.unreadable
        source.unreadable = True
        source.head_msg_id = max(source.head_msg_id, newest)
        async with self.db.write() as session:
            row = await session.get(Source, source.id)
            if row is not None:
                row.unreadable = True
                row.head_msg_id = max(row.head_msg_id or 0, newest)
                row.last_error = f"{reason}: Telegram returns no messages for this channel"[:1000]
                row.last_synced_at = now()
        if was_readable:
            log.info("source %s cannot be read: Telegram returns no history for it", source.title)

    async def _mark_readable(self, source: SourceRef, newest: int) -> None:
        """Trust a live read of the channel over the head of the last folder sync."""
        source.unreadable = False
        source.head_msg_id = newest
        async with self.db.write() as session:
            row = await session.get(Source, source.id)
            if row is not None:
                row.unreadable = False
                row.head_msg_id = newest
                row.last_error = None
                row.block_reason = None
                row.last_synced_at = now()

    async def _clear_unreadable(self, source: SourceRef) -> None:
        source.unreadable = False
        async with self.db.write() as session:
            row = await session.get(Source, source.id)
            if row is not None:
                row.unreadable = False
                row.last_error = None
                row.block_reason = None
                row.last_synced_at = now()

    async def _set_cursor(self, source: SourceRef, message_id: int) -> None:
        source.last_msg_id = message_id
        source.baselined = True
        async with self.db.write() as session:
            row = await session.get(Source, source.id)
            if row is not None:
                row.last_msg_id = message_id
                row.baselined = True
                row.last_synced_at = now()

    async def _touch_source(self, source: SourceRef) -> None:
        """Record a poll that reached the server and found nothing new.

        Without this a quiet channel and a stuck cursor look identical: the column
        only ever held the time of the last delivered message, so 46 of account 1's
        49 sources read as "not synced for hours" while the loop was visiting them
        every minute. `head_msg_id` then says how far behind the source really is.

        The write itself is deferred: sixty quiet channels used to mean sixty write
        transactions a minute on the single writer, every one of them setting the
        same two columns. `flush_touched` does it in one statement per round.
        """
        source.last_synced_at = now()
        if source.id not in self._touched:
            self._touched.append(source.id)

    async def flush_touched(self) -> None:
        """Write this round's "polled, nothing new" stamps in one statement."""
        if not self._touched:
            return
        ids = self._touched
        self._touched = []
        try:
            async with self.db.write() as session:
                await session.execute(
                    update(Source).where(Source.id.in_(ids)).values(last_synced_at=now(), last_error=None)
                )
        except Exception:  # bookkeeping must never stop the loop
            log.warning("could not record %s polled source(s)", len(ids))

    async def _mark_source_error(self, source_id: int, message: str) -> None:
        async with self.db.write() as session:
            row = await session.get(Source, source_id)
            if row is not None:
                row.last_error = message[:1000]

    async def _dispatch(self, messages: list, source: SourceRef, origin: str) -> None:
        if self.ingestor is None:
            return
        result = await self.ingestor.enqueue(source, messages, origin)
        self.last_event_at = now()
        highest = max(m.id for m in messages)
        if highest > source.last_msg_id and origin in ("live", "catchup"):
            source.last_msg_id = highest
            source.baselined = True
        if result["created"]:
            # Something worth copying came out of this channel, so it is busy: poll it
            # every round for a while. A channel whose messages all got filtered out
            # (ads, the wrong resolution) deliberately does not get the hot cadence --
            # asking it more often would only buy more of what was just thrown away.
            if source.used and origin in ("live", "catchup"):
                source.hot_until = time.monotonic() + float(self.settings.catchup_hot_window or 0.0)
            self.wake_workers()

    # -- manual actions ----------------------------------------------------
    async def backfill(self, route_id: int, limit: int = 200) -> dict:
        """Queue a backfill job and return immediately.

        The old version ran the whole scan inline, so the HTTP request blocked for
        minutes and a restart left no trace of what had happened. Jobs are rows now:
        progress is visible, and they can be cancelled.
        """
        async with self.db.read() as session:
            route = await session.get(Route, route_id)
            if route is None:
                return {"job_id": None, "error": "route not found"}
        async with self.db.write() as session:
            job = BackfillJob(
                route_id=route_id,
                status=JOB_RUNNING,
                params={"limit": max(1, limit)},
                total=0,
                done=0,
                skipped=0,
            )
            session.add(job)
            await session.flush()
            job_id = job.id
        task = asyncio.create_task(self._run_backfill(job_id), name=f"backfill-{job_id}")
        self._bg.add(task)
        task.add_done_callback(self._bg.discard)
        log.info("backfill job %s started for route %s (limit %s)", job_id, route_id, limit)
        return {"job_id": job_id, "status": JOB_RUNNING}

    async def _backfill_sources(self, job_id: int) -> tuple[list[SourceRef], int] | None:
        async with self.db.read() as session:
            job = await session.get(BackfillJob, job_id)
            if job is None:
                return None
            limit = int((job.params or {}).get("limit", 200))
            route = await session.get(Route, job.route_id)
            if route is None:
                return [], limit
            source_rows: list[Source] = []
            if route.source_id:
                row = await session.get(Source, route.source_id)
                if row is not None:
                    source_rows.append(row)
            elif route.folder_id:
                folder = await session.get(Folder, route.folder_id)
                if folder is not None:
                    source_rows = list(folder.sources)
            refs = [
                SourceRef(
                    id=row.id,
                    channel_id=row.channel_id,
                    access_hash=row.access_hash,
                    title=row.title,
                    username=row.username,
                    last_msg_id=row.last_msg_id or 0,
                    noforwards=bool(row.noforwards),
                    baselined=bool(row.baselined),
                )
                for row in source_rows
            ]
        return refs, limit

    async def _job_progress(self, job_id: int, **fields: Any) -> None:
        async with self.db.write() as session:
            job = await session.get(BackfillJob, job_id)
            if job is None:
                return
            for key, value in fields.items():
                setattr(job, key, value)

    async def _job_cancelled(self, job_id: int) -> bool:
        async with self.db.read() as session:
            job = await session.get(BackfillJob, job_id)
            return job is None or job.status == JOB_CANCELLED

    async def _finish_job(self, job_id: int, status: str, error: str | None = None) -> None:
        async with self.db.write() as session:
            job = await session.get(BackfillJob, job_id)
            if job is None:
                return
            job.status = status
            job.error = error[:1000] if error else None
            job.finished_at = now()
        self.bus.publish(
            {"type": "backfill", "account_id": self.account_id, "job_id": job_id, "status": status}
        )

    async def _run_backfill(self, job_id: int) -> None:
        processed = 0
        skipped = 0
        try:
            targets = await self._backfill_sources(job_id)
            if targets is None:
                return
            refs, limit = targets
            # An upper bound the bar can fill against: the loop below reads at most
            # `limit` messages per source, so this is the most it can ever scan.
            await self._job_progress(job_id, total=len(refs) * limit, done=0, skipped=0)
            for ref in refs:
                if await self._job_cancelled(job_id):
                    return
                if self.client is None:
                    raise RuntimeError("account is not connected")
                while self.throttled_for() > 0:
                    await asyncio.sleep(min(self.throttled_for(), 5.0))
                    if await self._job_cancelled(job_id):
                        return
                peer = types.InputPeerChannel(channel_id=ref.channel_id, access_hash=ref.access_hash or 0)
                batch: list = []
                for attempt in range(3):
                    try:
                        # A backfill reads history in bulk, so it pays the same pacer
                        # as the catch-up: fifty sources asked at full speed is how a
                        # manual job earns an account-wide cooldown.
                        await self._pace()
                        batch = []
                        async for message in self.client.iter_messages(peer, limit=limit):
                            batch.append(message)
                            if len(batch) % 100 == 0:
                                await self._pace()
                        self._history_clean()
                        break
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        error = classify(exc)
                        if error.flood_seconds and attempt < 2:
                            # One flooded source used to fail the whole job and leave
                            # the rest of the folder unread. Hold the read path, wait
                            # the window out, then ask this source again.
                            self.note_history_flood(error.flood_seconds)
                            log.warning(
                                "backfill job %s waits %ss: %s",
                                job_id,
                                error.flood_seconds,
                                error.message,
                            )
                            await asyncio.sleep(min(float(error.flood_seconds) + 1.0, 900.0))
                            continue
                        log.warning("backfill job %s skipped %s: %s", job_id, ref.title, error.message)
                        batch = []
                        break
                if not batch:
                    continue
                batch.sort(key=lambda message: message.id)
                if self.ingestor is not None:
                    result = await self.ingestor.enqueue(ref, batch, "backfill")
                    processed += len(batch)
                    skipped += int(result["skipped"])
                    await self._job_progress(job_id, done=processed, skipped=skipped)
                    if result["created"]:
                        self.wake_workers()
            # Sources that hold fewer messages than the limit never fill the bar; settle
            # on the real count so a finished job reads "N / N" instead of "60%".
            await self._job_progress(job_id, total=processed, done=processed, skipped=skipped)
            await self._finish_job(job_id, JOB_FINISHED)
            log.info("backfill job %s finished: %s messages, %s skipped", job_id, processed, skipped)
        except asyncio.CancelledError:
            await self._finish_job(job_id, JOB_CANCELLED, error="runtime stopped")
            raise
        except Exception as exc:
            log.exception("backfill job %s failed", job_id)
            await self._finish_job(job_id, JOB_FAILED, error=str(exc))


class RuntimeManager:
    """Owns one AccountRuntime per configured account."""

    def __init__(self, settings: Settings, db: Database, box: SecretBox, bus: EventBus) -> None:
        self.settings = settings
        self.db = db
        self.box = box
        self.bus = bus
        self.runtimes: dict[int, AccountRuntime] = {}
        # Decrypted proxy config; refreshed from the database on start and whenever
        # the operator saves a new one.
        self.proxy: dict[str, Any] | None = None
        # Bytes moved per account/rule/hour; flushed to SQLite by a background task.
        self.meter = TrafficMeter()
        # Strong references to fire-and-forget tasks (e.g. starting an account
        # right after login) so asyncio does not drop them.
        self._bg: set[asyncio.Task] = set()
        # Last cleanup pass, surfaced in /api/system/info so the operator can see
        # that the periodic job runs at all.
        self.maintenance: dict[str, Any] = {"last_run": None, "removed": {}}
        # Last automatic database copy, same idea: /api/system/info shows it so an
        # empty backup folder is a visible fact instead of a silent one.
        self.backups: dict[str, Any] = {"last_run": None, "last_file": None, "last_error": None}

    def spawn(self, coro, *, name: str | None = None) -> asyncio.Task:
        task = asyncio.create_task(coro, name=name)
        self._bg.add(task)
        task.add_done_callback(self._bg_done)
        return task

    def _bg_done(self, task: asyncio.Task) -> None:
        self._bg.discard(task)
        if task.cancelled():
            return
        exc = task.exception()
        if exc is not None:
            log.error("background task %s failed: %s", task.get_name(), exc, exc_info=exc)

    async def load_proxy(self) -> dict[str, Any] | None:
        self.proxy = await effective_proxy(self.db, self.box, self.settings.telegram_proxy)
        return self.proxy

    async def start_all(self) -> None:
        await self.load_proxy()
        self.spawn(self._maintenance_loop(), name="maintenance")
        self.spawn(self._backup_loop(), name="backup")
        self.spawn(self._rss_prune_loop(), name="rss-prune")
        self.spawn(self.meter.run(self.db, self.settings.traffic_flush_seconds), name="traffic")
        async with self.db.read() as session:
            account_ids = list((await session.scalars(select(Account.id))).all())
        if not account_ids:
            return
        # Concurrently: each account dials its own data centre, and one slow or
        # unreachable account must not hold up the others' start-up.
        await asyncio.gather(
            *(self.start_account(account_id, raise_on_error=False) for account_id in account_ids)
        )

    async def maintenance_once(self) -> dict[str, int]:
        """Prune bookkeeping tables and stale files that would otherwise grow forever."""
        removed = await prune_once(
            self.db,
            self.settings.dedupe_window_days,
            delivery_days=self.settings.delivery_retention_days,
            traffic_days=self.settings.traffic_retention_days,
        )
        # A failed delivery keeps its bytes so the retry can resume, but the row of a
        # skipped delivery never comes back: only files nobody has touched inside the
        # keep window are removed. Each account writes into media/<account_id>/.
        removed["temp"] = sweep_temp(self.settings.media_dir, self.settings.media_keep_hours)
        # Thumbnails are a convenience, not data: a month of them is plenty
        # and they would otherwise pin every preview ever looked at.
        removed["thumbs"] = thumbs.prune(self.settings, self.settings.thumb_retention_days)
        # Dropped socket warnings are counted by the log filter instead of written
        # out; a number here is the only way to tell a flaky network from a quiet one.
        quiet = logfilter.take()
        if quiet:
            log.info("transport: %d socket warning(s) suppressed since the last pass", quiet)
        self.maintenance = {"last_run": utc_iso(now()), "removed": removed, "quiet": quiet}
        if any(removed.values()):
            self.bus.publish({"type": "maintenance", **removed})
        return removed

    async def _maintenance_loop(self) -> None:
        interval = max(self.settings.maintenance_interval, 600.0)
        while True:
            try:
                await self.maintenance_once()
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("maintenance loop failed")
                await asyncio.sleep(300)


    async def backup_once(self) -> dict[str, Any] | None:
        """Take one rotating copy of the database and remember how it went."""
        if self.settings.db_file is None:
            # Postgres: pg_dump is the operator's job, and guessing at it here would
            # only produce a file that looks like a backup but is not one.
            return None
        try:
            result = await backup_store.create(self.settings)
        except Exception as exc:  # one failed copy must not kill the loop
            self.backups = {
                "last_run": utc_iso(now()),
                "last_file": None,
                "last_error": str(exc),
                "removed": [],
            }
            log.exception("automatic backup failed")
            return None
        self.backups = {
            "last_run": utc_iso(now()),
            "last_file": result["file"]["name"],
            "last_bytes": result["file"]["bytes"],
            "last_error": None,
            "removed": result["removed"],
            "total_bytes": result["total_bytes"],
        }
        log.info(
            "backup: wrote %s (%s), removed %s old file(s)",
            result["file"]["name"],
            human_bytes(result["file"]["bytes"]),
            len(result["removed"]),
        )
        return result

    async def _backup_loop(self) -> None:
        """Write a database copy on a schedule of its own (default: daily)."""
        interval = float(getattr(self.settings, "backup_interval", 0.0) or 0.0)
        if interval <= 0:
            return
        # Let the accounts connect and the first catch-up pass settle: copying a
        # database that is being written hard is safe, but starting the copy in the
        # same second as the startup sweep gains nothing.
        await asyncio.sleep(min(300.0, interval / 4))
        while True:
            try:
                await self.backup_once()
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("backup loop failed")
                await asyncio.sleep(300)

    async def _rss_prune_loop(self) -> None:
        """Keep the RSS store honest on its own clock.

        The bookkeeping loop runs every six hours, which is far too slow for a fifteen
        day retention that people watch: an original should disappear on the day it
        expires, not up to six hours later.
        """
        interval = max(float(getattr(self.settings, "rss_prune_interval", 900)), 300.0)
        while True:
            try:
                stats = await rss_retention.prune_once(self.db, self.settings)
                if any(stats.values()):
                    self.bus.publish({"type": "rss-prune", **stats})
                await asyncio.sleep(interval)
            except asyncio.CancelledError:
                raise
            except Exception:  # a chore must not kill the loop
                log.exception("rss prune loop failed")
                await asyncio.sleep(300)

    async def start_account(self, account_id: int, raise_on_error: bool = True) -> AccountRuntime | None:
        runtime = self.runtimes.get(account_id)
        if runtime is not None and runtime._started:
            return runtime
        runtime = AccountRuntime(self.settings, self.db, self.box, self.bus, account_id, proxy=self.proxy)
        runtime.meter = self.meter
        try:
            await runtime.start()
        except Exception as exc:
            log.warning("account %s failed to start: %s", account_id, exc)
            await runtime.stop()
            if raise_on_error:
                raise
            return None
        self.runtimes[account_id] = runtime
        return runtime

    async def stop_account(self, account_id: int) -> None:
        runtime = self.runtimes.pop(account_id, None)
        if runtime is not None:
            await runtime.stop()

    async def restart_account(self, account_id: int) -> AccountRuntime | None:
        await self.stop_account(account_id)
        return await self.start_account(account_id)

    async def apply_proxy(self, proxy: dict[str, Any] | None) -> None:
        """Swap the proxy and reconnect every account with it."""
        self.proxy = proxy
        await self.stop_all()
        await self.start_all()

    async def stop_all(self) -> None:
        for account_id in list(self.runtimes):
            await self.stop_account(account_id)
        for task in list(self._bg):
            task.cancel()
        if self._bg:
            await asyncio.gather(*self._bg, return_exceptions=True)
        self._bg.clear()
        # The meter keeps up to traffic_flush_seconds of bytes in memory. A deploy or a
        # proxy change must not drop them: the delivery rows were written as each file
        # settled, so a lost batch shows up as buckets that are smaller than the rows
        # they should add up to (0.94 GB over one day of redeploys).
        if self.meter is not None:
            try:
                await self.meter.flush(self.db)
            except Exception:  # on the way out, nothing left to retry
                log.warning("could not write the last traffic buckets")

    def get(self, account_id: int) -> AccountRuntime | None:
        return self.runtimes.get(account_id)
