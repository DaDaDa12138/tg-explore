"""Request pacing shared by the download and the upload path.

Telegram meters file traffic per account, not per file. Eight streams that each
retry on their own after a FLOOD_PREMIUM_WAIT wake up together, ask again, and
collect a fresh penalty -- a 3 second pause turns into ten. Measured on this host,
a single 1 GB upload absorbed 328 of them and settled at 1.4 MB/s while a Premium
account, whose budget is far higher, moved the same kind of file at 13 MB/s.

Two mechanisms fix that, and both directions use them:

* one account-wide window (see `UploadGovernor`) that every stream waits out, so a
  penalty is paid once instead of once per stream;
* one `RequestPacer` that spaces the requests out, so the burst that provokes the
  penalty never leaves the process.

The limit itself is unpublished and moves with account tier, datacenter and time of
day, so the rate is AIMD rather than a constant: cut it on a penalty, creep back
while the line stays quiet, and it settles wherever this account stops being
throttled.
"""

from __future__ import annotations

import asyncio
import logging
import time

log = logging.getLogger(__name__)

# Longest single sleep we sit through before re-checking the window. A long
# FLOOD_WAIT must not block a cancellation for minutes.
MAX_THROTTLE_SLEEP = 30.0
MAX_WINDOW_STEPS = 8
# How many requests per second each in-flight slot is worth. A slot is one 512 KB
# chunk, so two requests per slot keeps the slot busy without stacking a queue.
DOWNLOAD_RATE_PER_SLOT = 2.0
MIN_DOWNLOAD_RATE = 2.0
UPLOAD_RATE_PER_SLOT = 2.0
MIN_UPLOAD_RATE = 1.5
# A single penalty usually arrives on every stream at once; only the first one
# inside this window may shrink the rate, or sixteen streams would each halve it.
PACER_SHRINK_COOLDOWN = 1.0
PACER_SHRINK = 0.85
# A per-datacenter pacer is told something much more specific than "slow down": one
# DC refusing a burst while the others stream at 20 MB/s means this DC's budget, not
# the account's, is spent. A 30% trim gets there in a handful of penalties, and the
# floor is 8 requests a second (4 MB/s) rather than "as slow as possible": DC4 takes
# about 16 requests a second from this account before it starts refusing, so a rate
# that collapses to 1 is a self-inflicted wound.
DC_PACER_SHRINK = 0.7
DC_PACER_FLOOR = 8.0
# A pacer for a datacenter this process has never talked to used to start at the
# ceiling, which is the account's budget and not the datacenter's. The first DC4 file
# after every restart then opened at 64 req/s and was refused six times in thirty
# seconds (64.0 -> 44.8 -> 31.4 -> 22.0 -> 15.4 -> 10.8 -> 8.0), and each of those
# bursts also shrank the shared account pacer. DC4 has never taken more than 16
# requests a second and stops getting faster well below that: 12 req/s of 512 KB
# chunks is 6 MB/s, which is its whole bandwidth. DC1 and DC5 are nothing like it --
# they stream 15.8 MB/s, about 31 chunks a second, without a single refusal. So a cold
# pacer starts at 12 and grows by half of itself if the datacenter really is faster.
DC_PACER_START = 12.0
# One penalty on its own is not proof that the account is over its budget: a single
# stuck file can collect them every minute while everything else runs clean, and
# shrinking for that pins the whole account at the floor. Two inside this window is
# a burst, and only a burst may shrink the rate.
PACER_SHRINK_WINDOW = 5.0
PACER_SHRINK_EVENTS = 2
# Growth fills the gap under the wall, or grows by half of itself while no wall is
# known yet, so a rate that was knocked down to the floor climbs back in a few steps
# instead of forty and a cold pacer finds a fast datacenter's real ceiling quickly.
PACER_GROW_AFTER = 16
PACER_GROW_STEP = 0.15
PACER_WALL_FILL = 0.5
# Doubling a rate that has never been refused overshoots the wall by too much: on
# 2026-11-01 a cold DC4 pacer went 12 -> 24 -> 48 -> 64 in 83 seconds and paid five
# refusals (64.0 -> 44.8 -> 31.4 -> 22.0 -> 15.4 -> 10.8) for a datacenter that had
# not moved at all. Half of itself reaches 64 in five steps and meets a 16 req/s wall
# at 18 instead of 64.
PACER_GROW_FRACTION = 0.5
# Growth also waits for wall clock, not just for clean requests. Sixteen clean
# requests at 16 req/s is one second, so the rate used to climb back to the ceiling
# within half a minute of every penalty and bounce straight off the limit again --
# a sawtooth whose teeth are all FLOOD_WAITs. Five seconds between steps lets the
# line stay quiet long enough to prove it can hold the higher rate; a per-DC pacer
# waits longer, because one DC's ceiling is what we are trying to find.
PACER_GROW_SECONDS = 5.0
DC_PACER_GROW_SECONDS = 15.0
# A pacer that has just backed off knows the rate that was refused. Climbing
# straight back to the ceiling is how the same wall gets hit every half minute:
# DC4 logged 88 backoffs in one day, each starting at ~15 req/s, because growth
# went from 10.7 to 13.4 in one proportional step and past 15 in the next. Aim
# just under the rate that was refused instead, and let that memory fade 10%
# every ten minutes so a datacenter that got faster is found again.
PACER_WALL_MARGIN = 0.9
PACER_WALL_RELAX_SECONDS = 600.0
PACER_WALL_RELAX_STEP = 1.1


class RequestPacer:
    """Spaces requests, and backs the rate off when Telegram pushes back.

    Opening sixteen streams at once is a burst Telegram reads as abuse. Measured on
    a Premium account, the first FLOOD_PREMIUM_WAIT arrived within half a second of
    every resume and the mandatory pauses then ate 78% of the wall clock -- a 2.5 s
    pause every 3.2 s -- leaving 2.7 MB/s out of a clean 14 MB/s. Spacing the
    requests keeps the account under the limit instead of bouncing off it.
    """

    __slots__ = (
        "ceiling",
        "floor",
        "rate",
        "clean",
        "label",
        "shrink",
        "grow_seconds",
        "_next",
        "_shrunk_at",
        "_grown_at",
        "_recent",
        "_wall",
        "_wall_at",
    )

    def __init__(
        self,
        ceiling: float,
        floor: float = MIN_DOWNLOAD_RATE,
        label: str = "download",
        shrink: float = PACER_SHRINK,
        grow_seconds: float = PACER_GROW_SECONDS,
        start: float | None = None,
    ) -> None:
        self.ceiling = max(float(floor), float(ceiling))
        self.floor = min(float(floor), self.ceiling)
        self.shrink = min(0.95, max(0.1, float(shrink)))
        self.grow_seconds = max(0.0, float(grow_seconds))
        # A pacer opens at its ceiling unless the caller knows better. The ceiling is
        # the account's budget; a datacenter's own limit can be four times lower, and
        # opening there is what cost DC4 six penalties in the first thirty seconds of
        # every restart.
        self.rate = self.ceiling if start is None else min(self.ceiling, max(self.floor, float(start)))
        self.clean = 0
        self.label = label
        # Monotonic deadline of the next allowed request; a leaky bucket, so an idle
        # pacer does not bank a burst of credit to spend later.
        self._next = 0.0
        self._shrunk_at = -1e9
        self._grown_at = -1e9
        # The penalties inside the current burst window, keyed by what was refused:
        # a dict rather than a list, so the account pacer can tell one datacenter
        # complaining twice from two datacenters complaining at once.
        self._recent: dict[object, float] = {}
        # The lowest rate this pacer was running at when a burst was refused, and
        # when that was learned. 0.0 means nothing has been refused yet.
        self._wall = 0.0
        self._wall_at = -1e9

    async def wait(self) -> None:
        now = time.monotonic()
        slot = now if self._next < now else self._next
        self._next = slot + 1.0 / self.rate
        if slot > now:
            await asyncio.sleep(slot - now)

    def hold(self, seconds: float) -> None:
        """Stop handing out slots for a while, without anyone sleeping on a permit.

        This is the download counterpart of the upload governor's window: the penalty
        is paid once by the pacer's clock, and every stream of this datacenter waits
        it out in `wait()` -- outside the gate, so the permit stays free for another
        file instead of being parked on a sleeping coroutine.
        """
        if seconds > 0:
            self._next = max(self._next, time.monotonic() + float(seconds))

    def _cap(self, now: float) -> float:
        """The highest rate worth trying, given the wall this pacer last hit.

        Without it growth walks back into the same refusal every thirty seconds;
        with it the line settles just under the wall and only probes higher after
        ten minutes of clean streaming.

        One step per call, with the clock restarted from now: this runs only from
        `on_clean`, so the call is proof the pacer is in use at this moment, while
        the gap behind it may be a night in which this datacenter had no file at
        all. The old loop multiplied the wall once for every ten idle minutes --
        overnight on 2026-11-02 DC4's 12.7 req/s wall became 27.3, and the first
        file of the morning paid four refusals to learn what it already knew.
        """
        if self._wall <= 0:
            return self.ceiling
        if now - self._wall_at > PACER_WALL_RELAX_SECONDS:
            self._wall *= PACER_WALL_RELAX_STEP
            self._wall_at = now
            if self._wall >= self.ceiling:
                self._wall = 0.0
                return self.ceiling
        return min(self.ceiling, self._wall * PACER_WALL_MARGIN)

    def on_clean(self) -> None:
        """Record a request that came back without a penalty."""
        self.clean += 1
        if self.clean < PACER_GROW_AFTER:
            return
        now = time.monotonic()
        cap = self._cap(now)
        if self.rate >= cap:
            return
        if now - self._grown_at < self.grow_seconds:
            return
        before = self.rate
        # Climb into the gap under the wall, not a share of the whole ceiling. DC4 at
        # 9.4 req/s used to take a 2.7 req/s step straight into the rate it had just
        # been refused at, so it could never settle below its wall and saw-toothed
        # between 8 and 16 req/s for hours. The step is safe to make large because
        # the cap bounds it: growth can reach the rate that was refused, never pass
        # it. Until something has been refused here there is no wall to respect, so
        # the rate grows by half of itself -- enough to find a fast datacenter's
        # ceiling in five steps, slow enough not to leap four times over a slow one.
        step = (cap - self.rate) * PACER_WALL_FILL if self._wall_at > 0 else self.rate * PACER_GROW_FRACTION
        step = max(PACER_GROW_STEP, step)
        self.rate = min(cap, self.rate + step)
        self.clean = 0
        self._grown_at = now
        log.debug("%s pacing recovered: %.1f -> %.1f req/s", self.label, before, self.rate)

    def on_throttled(self, source: object = None) -> None:
        """Telegram pushed back: slow down, but only for a burst of penalties.

        `source` names what was refused, for the one pacer that needs it: the account
        pacer takes the datacenter id, so only a *second* datacenter being refused
        inside the window counts as a burst. Counting calls instead is what let DC4
        alone walk the account from 64 to 6.5 req/s, dragging DC1 and DC5 -- which had
        never been refused at all -- down to a quarter of their rate. Without a source
        a call counts on its own, which is what the upload governor, the history pacer
        and a datacenter's own pacer want.
        """
        now = time.monotonic()
        key = object() if source is None else source
        self._recent = {seen: stamp for seen, stamp in self._recent.items() if now - stamp <= PACER_SHRINK_WINDOW}
        self._recent[key] = now
        if len(self._recent) < PACER_SHRINK_EVENTS:
            # A lone penalty is one unlucky file, not an overloaded account. Keep the
            # growth counter: shrinking here is what used to strand the account at the
            # floor for hours while everything else was running clean.
            log.debug("%s saw a lone penalty; holding %.1f req/s", self.label, self.rate)
            return
        self.clean = 0
        if now - self._shrunk_at < PACER_SHRINK_COOLDOWN:
            return
        self._shrunk_at = now
        # Growth starts its clock over: the next step has to earn a full quiet period
        # on top of this penalty, or the rate climbs back into the same wall.
        self._grown_at = now
        before = self.rate
        self.rate = max(self.floor, self.rate * self.shrink)
        self._wall = before if self._wall <= 0 else min(self._wall, before)
        self._wall_at = now
        if before - self.rate >= 0.5:
            log.info("%s pacing backed off: %.1f -> %.1f req/s", self.label, before, self.rate)


class UploadGovernor:
    """Account-wide pacing for SaveFilePart, shared by every upload stream.

    Without it each stream sleeps `seconds + 1` on its own penalty and the whole
    herd wakes up at the same moment, which is how one 1 GB file collected 328
    FLOOD_PREMIUM_WAITs and never got past 1.4 MB/s. The window below is the upload
    counterpart of `Sender._throttle_until`: while it runs, no stream asks at all,
    and the pacer keeps them spaced out once it expires.
    """

    __slots__ = ("pacer", "until")

    def __init__(self, ceiling: float, floor: float = MIN_UPLOAD_RATE) -> None:
        self.pacer = RequestPacer(ceiling, floor, label="upload")
        self.until = 0.0

    async def wait(self) -> None:
        # Bounded: a window longer than MAX_THROTTLE_SLEEP * MAX_WINDOW_STEPS lets the
        # request through early, which costs one more penalty and re-extends it.
        # Better that than a loop that cannot make progress.
        for _ in range(MAX_WINDOW_STEPS):
            delay = self.until - time.monotonic()
            if delay <= 0:
                break
            await asyncio.sleep(min(delay, MAX_THROTTLE_SLEEP))
        await self.pacer.wait()

    def on_clean(self) -> None:
        self.pacer.on_clean()

    def on_flood(self, seconds: float) -> bool:
        """Extend the account window; returns True when it actually moved."""
        deadline = time.monotonic() + max(0.0, float(seconds))
        self.pacer.on_throttled()
        if deadline <= self.until:
            return False
        moved = deadline > self.until + 1.0
        self.until = deadline
        return moved
