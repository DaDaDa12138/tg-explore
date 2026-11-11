"""Traffic settings: quota, billing cycle, calibration and host counters.

The quota is the provider's monthly allowance, so it is expressed in the operator's
calendar (a provider that resets on the 1st means local midnight on the 1st), while
every timestamp in the database stays UTC. Only this module needs to care.
"""
from __future__ import annotations

import calendar
import logging
from datetime import datetime, timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import func, select

from app.db.models import AppSetting, HostSample
from app.db.session import Database
from app.settings_store import save_setting
from app.utils import now, utc_iso

log = logging.getLogger(__name__)

TRAFFIC_KEY = "traffic"
# Which counter the provider bills: most VPS plans only count what leaves the box.
DIRECTIONS = ("up", "down", "total")
DEFAULT_TRAFFIC: dict[str, Any] = {
    "quota_bytes": 0,
    "quota_direction": "up",
    "reset_day": 1,
    # Manual calibration: "the panel says X", expressed as an offset so history is
    # never rewritten and a new cycle simply drops the stale offset.
    "offset_bytes": 0,
    "offset_cycle": "",
    "calibrated_at": "",
}
# A sampler that stops reporting must not look like "zero used".
STALE_AFTER = timedelta(minutes=30)
# How far back to look for a sample that carried the disk payload: a sampler that
# only sends NIC counters writes one row every five minutes, so this covers hours.
DISK_SCAN = 200


def zone(name: str) -> ZoneInfo:
    try:
        return ZoneInfo(name)
    except Exception:  # a bad TZ name must not break the page
        log.warning("unknown timezone %r, falling back to UTC", name)
        return ZoneInfo("UTC")


def _record(payload: dict[str, Any] | None) -> dict[str, Any]:
    """Merge a stored record with the defaults and coerce every field."""
    stored = payload if isinstance(payload, dict) else {}
    record = dict(DEFAULT_TRAFFIC)
    record.update({key: stored[key] for key in DEFAULT_TRAFFIC if key in stored})
    try:
        record["quota_bytes"] = max(0, int(record["quota_bytes"] or 0))
    except (TypeError, ValueError):
        record["quota_bytes"] = 0
    if record["quota_direction"] not in DIRECTIONS:
        record["quota_direction"] = "up"
    try:
        record["reset_day"] = min(31, max(1, int(record["reset_day"] or 1)))
    except (TypeError, ValueError):
        record["reset_day"] = 1
    try:
        record["offset_bytes"] = int(record["offset_bytes"] or 0)
    except (TypeError, ValueError):
        record["offset_bytes"] = 0
    record["offset_cycle"] = str(record["offset_cycle"] or "")
    record["calibrated_at"] = str(record["calibrated_at"] or "")
    return record


async def load_traffic(db: Database) -> dict[str, Any]:
    async with db.read() as session:
        row = await session.get(AppSetting, TRAFFIC_KEY)
    return _record(row.value if row is not None else None)


async def save_traffic(db: Database, payload: dict[str, Any]) -> dict[str, Any]:
    record = _record(payload)
    await save_setting(db, TRAFFIC_KEY, record)
    return record


def cycle_window(reset_day: int, at: datetime, tz: ZoneInfo) -> tuple[datetime, datetime]:
    """The billing cycle containing `at`, as naive UTC (start, end)."""
    local = at.replace(tzinfo=timezone.utc).astimezone(tz)

    def boundary(year: int, month: int) -> datetime:
        # A provider that resets on the 31st still resets on the 28th in February.
        day = min(max(1, int(reset_day)), calendar.monthrange(year, month)[1])
        return datetime(year, month, day, 0, 0, tzinfo=tz)

    start = boundary(local.year, local.month)
    if local < start:
        year, month = (local.year - 1, 12) if local.month == 1 else (local.year, local.month - 1)
        start = boundary(year, month)
    year, month = (start.year + 1, 1) if start.month == 12 else (start.year, start.month + 1)
    end = boundary(year, month)
    return (
        start.astimezone(timezone.utc).replace(tzinfo=None),
        end.astimezone(timezone.utc).replace(tzinfo=None),
    )


def quota_used(down: int, up: int, direction: str) -> int:
    if direction == "down":
        return int(down)
    if direction == "total":
        return int(down) + int(up)
    return int(up)


# A projection from the first hour of a cycle is noise, not a forecast: a single
# album download would look like "the quota is gone by Thursday".
FORECAST_AFTER = timedelta(hours=6)


def forecast(
    used: int,
    quota: int,
    start: datetime,
    end: datetime,
    at: datetime,
    *,
    after: timedelta = FORECAST_AFTER,
) -> dict[str, Any] | None:
    """Project the cycle from what has been measured so far.

    The quota is a monthly allowance that resets on `reset_day`, so "are we going to
    run out before the reset" is a question about the pace, not about the total:
    30% used on day 27 is fine, 30% used on day 2 is not. Everything here is derived
    from `used` and the wall clock, so a calibration offset is projected as well --
    it is our best estimate of what the provider counts.

    Returns None when there is nothing honest to say: no quota configured, or the
    cycle has only just started.
    """
    if quota <= 0:
        return None
    span = (end - start).total_seconds()
    elapsed = (at - start).total_seconds()
    if span <= 0 or elapsed <= 0 or elapsed > span:
        return None
    if elapsed < after.total_seconds():
        return None
    per_second = max(0.0, float(used)) / elapsed
    projected = int(per_second * span)
    remaining = max(0, int(quota) - int(used))
    # How long the allowance lasts at the current pace; None when nothing is moving.
    left = remaining / per_second if per_second > 0 else None
    return {
        "per_day": int(per_second * 86400),
        "projected": projected,
        "remaining": remaining,
        "days_elapsed": round(elapsed / 86400, 2),
        "days_total": round(span / 86400, 2),
        "days_left": None if left is None else round(left / 86400, 1),
        # Tagged UTC like every other timestamp the API emits: the frontend parses
        # this with Date(), and a bare value would be read as local time.
        "exhausts_at": None if left is None else utc_iso(at + timedelta(seconds=left)),
        "over": projected > int(quota),
        "ratio": round(projected / int(quota), 4),
    }


def offset_for(record: dict[str, Any], start: datetime) -> int:
    """The calibration offset, but only while it belongs to the current cycle."""
    if record.get("offset_cycle") != start.isoformat():
        return 0
    return int(record.get("offset_bytes") or 0)


async def record_sample(
    db: Database,
    rx: int,
    tx: int,
    *,
    iface: str = "",
    boot_id: str = "",
    disk: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Store one host reading and the delta it implies.

    Counters are cumulative since boot, so the useful number is the difference to
    the previous reading. A changed boot_id (the host rebooted) or a counter that
    went backwards means the count restarted at zero, and the new value *is* the
    traffic since then.
    """
    rx = max(0, int(rx))
    tx = max(0, int(tx))
    async with db.write() as session:
        previous = (
            await session.scalars(select(HostSample).order_by(HostSample.taken_at.desc(), HostSample.id.desc()).limit(1))
        ).first()
        down = up = 0
        if previous is not None:
            same_boot = not previous.boot_id or not boot_id or previous.boot_id == boot_id
            if same_boot and rx >= int(previous.rx_bytes or 0) and tx >= int(previous.tx_bytes or 0):
                down = rx - int(previous.rx_bytes or 0)
                up = tx - int(previous.tx_bytes or 0)
            else:
                # Reboot (or a counter reset): everything since then is new.
                down, up = rx, tx
        row = HostSample(
            taken_at=now(),
            boot_id=(boot_id or None),
            iface=(iface or None),
            rx_bytes=rx,
            tx_bytes=tx,
            down_bytes=down,
            up_bytes=up,
            disk_json=disk,
        )
        session.add(row)
        taken_at = row.taken_at
    return {"taken_at": taken_at, "down": down, "up": up}


async def host_usage(db: Database, since: datetime | None = None) -> dict[str, Any]:
    """Host bytes recorded since `since` (None = everything we ever sampled)."""
    where = [] if since is None else [HostSample.taken_at >= since]
    async with db.read() as session:
        down, up = (
            await session.execute(
                select(
                    func.coalesce(func.sum(HostSample.down_bytes), 0),
                    func.coalesce(func.sum(HostSample.up_bytes), 0),
                ).where(*where)
            )
        ).one()
        samples = int((await session.scalar(select(func.count(HostSample.id)).where(*where))) or 0)
        last = (
            await session.scalars(select(HostSample).order_by(HostSample.taken_at.desc(), HostSample.id.desc()).limit(1))
        ).first()
    last_at = last.taken_at if last is not None else None
    return {
        "down": int(down or 0),
        "up": int(up or 0),
        "samples": samples,
        "last_sample_at": last_at,
        "iface": last.iface if last is not None else None,
        "stale": bool(last_at is None or (now() - last_at) > STALE_AFTER),
    }


async def host_disk(db: Database) -> dict[str, Any]:
    """The disk picture from the most recent sample that carried one.

    A sampler that only reports NIC counters (an older script) must not hide the
    numbers a newer one already pushed, so the lookup walks back over recent rows
    and takes the first with a payload. It scans instead of filtering on
    "disk_json IS NOT NULL" because a JSON column stores a missing payload as the
    four characters "null" unless none_as_null is set, and rows written either way
    must both be skipped.
    """
    async with db.read() as session:
        rows = (
            await session.scalars(
                select(HostSample).order_by(HostSample.taken_at.desc(), HostSample.id.desc()).limit(DISK_SCAN)
            )
        ).all()
    row = next((item for item in rows if isinstance(item.disk_json, dict) and item.disk_json), None)
    if row is None:
        return {
            "available": False,
            "stale": True,
            "last_sample_at": None,
            "path": None,
            "total": 0,
            "used": 0,
            "free": 0,
            "docker": None,
        }
    payload = row.disk_json or {}
    last_at = row.taken_at
    return {
        "available": True,
        "stale": bool(last_at is None or (now() - last_at) > STALE_AFTER),
        "last_sample_at": last_at,
        "path": payload.get("path"),
        "total": int(payload.get("total") or 0),
        "used": int(payload.get("used") or 0),
        "free": int(payload.get("free") or 0),
        "docker": payload.get("docker") or None,
    }
