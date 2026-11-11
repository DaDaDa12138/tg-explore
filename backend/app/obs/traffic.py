"""Byte accounting for everything the pipeline moves.

Two layers, because they answer two different questions:

* the meter in this module sees every GetFile chunk and every SaveFilePart, so it
  can say *who* used the bytes (account, rule, hour) — but only for this project;
* the host's interface counters (pushed by `scripts/host-traffic.sh`) say what the
  whole machine used, including everything else running on it.

Neither can replace the other: a container cannot read the host's counters (procfs
and sysfs both resolve inside the reader's network namespace), and the host cannot
say which rule spent the bytes. The console shows both and their difference.

Bytes are Telegram payload bytes, not wire bytes: expect the provider's panel to be
a few percent higher because of MTProto and TCP/IP framing.
"""
from __future__ import annotations

import asyncio
import logging
from contextvars import ContextVar
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select

from app.db.models import TrafficBucket
from app.db.session import Database
from app.utils import now

log = logging.getLogger(__name__)

# Which rule is responsible for the bytes being moved right now. The worker sets it
# per delivery and the sender reads it on every meter call. ContextVars follow the
# task, so comment threads running side by side never inherit each other's rule.
CURRENT_ROUTE: ContextVar[int | None] = ContextVar("traffic_route", default=None)
# The delivery that caused the bytes, so the drawer can show its own numbers.
CURRENT_DELIVERY: ContextVar[int | None] = ContextVar("traffic_delivery", default=None)

HOUR = timedelta(hours=1)
# Refuse to grow without bound when the database is unwritable for hours.
MAX_PENDING = 4096


def hour_of(when: datetime) -> datetime:
    """Truncate to the hour bucket the row belongs to."""
    return when.replace(minute=0, second=0, microsecond=0)


class TrafficMeter:
    """Accumulates bytes in memory and folds them into hourly rows.

    Writes are batched on purpose: one INSERT per chunk would add a transaction to
    every 512 KB of every download. A flush every `traffic_flush_seconds` costs one
    transaction per touched (account, rule, hour) triple instead.
    """

    def __init__(self) -> None:
        self._buckets: dict[tuple[int, int, datetime], list[int]] = {}
        self._by_delivery: dict[int, list[int]] = {}
        self._lock = asyncio.Lock()

    # -- recording ---------------------------------------------------------
    def add(self, account_id: int, down: int = 0, up: int = 0, *, when: datetime | None = None) -> None:
        """Count bytes moved for `account_id` under the current route and delivery."""
        down = int(down or 0)
        up = int(up or 0)
        if down <= 0 and up <= 0:
            return
        route_id = int(CURRENT_ROUTE.get() or 0)
        key = (int(account_id), route_id, hour_of(when or now()))
        slot = self._buckets.get(key)
        if slot is None:
            slot = [0, 0]
            self._buckets[key] = slot
        slot[0] += down
        slot[1] += up
        delivery_id = CURRENT_DELIVERY.get()
        if delivery_id is not None:
            entry = self._by_delivery.setdefault(int(delivery_id), [0, 0])
            entry[0] += down
            entry[1] += up
        if len(self._buckets) > MAX_PENDING:
            self._trim()

    def take_delivery(self, delivery_id: int) -> tuple[int, int]:
        """Bytes this delivery moved since the last call (download, upload)."""
        entry = self._by_delivery.pop(int(delivery_id), None)
        if not entry:
            return 0, 0
        return entry[0], entry[1]

    def pending(self) -> int:
        return len(self._buckets)

    def _trim(self) -> None:
        """Keep the newest half when the database has been unreachable for hours."""
        keep = sorted(self._buckets.items(), key=lambda item: item[0][2])[-(MAX_PENDING // 2) :]
        dropped = len(self._buckets) - len(keep)
        self._buckets = dict(keep)
        log.warning("traffic buckets overflowed; dropped %s oldest hour(s)", dropped)

    # -- persistence -------------------------------------------------------
    async def flush(self, db: Database) -> int:
        """Write the accumulated hours; returns how many rows were touched."""
        if not self._buckets:
            return 0
        async with self._lock:
            batch = self._buckets
            self._buckets = {}
        try:
            async with db.write() as session:
                for (account_id, route_id, bucket), (down, up) in batch.items():
                    row = (
                        await session.scalars(
                            select(TrafficBucket).where(
                                TrafficBucket.account_id == account_id,
                                TrafficBucket.route_id == route_id,
                                TrafficBucket.bucket == bucket,
                            )
                        )
                    ).first()
                    if row is None:
                        session.add(
                            TrafficBucket(
                                account_id=account_id,
                                route_id=route_id,
                                bucket=bucket,
                                down_bytes=down,
                                up_bytes=up,
                            )
                        )
                    else:
                        row.down_bytes = int(row.down_bytes or 0) + down
                        row.up_bytes = int(row.up_bytes or 0) + up
        except BaseException:
            # Put the batch back so the next tick retries instead of losing it.
            for key, value in batch.items():
                slot = self._buckets.setdefault(key, [0, 0])
                slot[0] += value[0]
                slot[1] += value[1]
            raise
        return len(batch)

    async def run(self, db: Database, interval: float) -> None:
        """Flush forever; the runtime spawns this next to the maintenance loop."""
        while True:
            try:
                await asyncio.sleep(max(5.0, float(interval)))
                written = await self.flush(db)
                if written:
                    log.debug("flushed %s traffic bucket(s)", written)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("traffic flush failed; keeping %s bucket(s) in memory", self.pending())
                await asyncio.sleep(30.0)


def totals(rows: list[Any]) -> tuple[int, int]:
    """Sum (down, up) over ORM rows or tuples that carry the two columns."""
    down = sum(int(getattr(row, "down_bytes", 0) or 0) for row in rows)
    up = sum(int(getattr(row, "up_bytes", 0) or 0) for row in rows)
    return down, up
