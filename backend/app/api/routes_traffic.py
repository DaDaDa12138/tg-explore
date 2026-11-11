"""Traffic accounting: what this project moved, and what the whole host moved.

Two sources are shown side by side because neither is sufficient on its own:

* hourly buckets written by the meter (per account and per rule);
* the host's own interface counters, pushed by scripts/host-traffic.sh on a cron,
  which include everything else running on the machine.

The provider bills the host, so the quota bar prefers host numbers and falls back to
project numbers (flagged as such) when the sampler is not installed.
"""
from __future__ import annotations

import secrets
from datetime import datetime, timedelta, timezone
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.api.deps import current_user, get_app_config, get_db, get_runtimes
from app.api.schemas import CalibrateOut, HostSampleOut, TrafficOverviewOut, TrafficSettingsOut
from app.config import Settings
from app.db.models import Account, Destination, Folder, Route, TrafficBucket
from app.db.session import Database
from app.obs import disk as disk_probe
from app.traffic_store import (
    DIRECTIONS,
    cycle_window,
    forecast,
    host_disk,
    host_usage,
    load_traffic,
    offset_for,
    quota_used,
    record_sample,
    save_traffic,
    zone,
)
from app.utils import now, utc_iso

router = APIRouter(prefix="/api/traffic", tags=["traffic"])

# 1 GB in the settings form. Providers advertise decimal terabytes, but every other
# size in this console is binary, and being 7% off on a quota is worse than being
# consistent with the rest of the page.
GB = 1024 ** 3
MAX_SERIES_POINTS = 400


class TrafficSettingsPayload(BaseModel):
    quota_gb: float = Field(default=0, ge=0, le=1_000_000)
    quota_direction: str = "up"
    reset_day: int = Field(default=1, ge=1, le=31)


class CalibratePayload(BaseModel):
    host_total_gb: float = Field(ge=0, le=10_000_000)


class HostDockerPayload(BaseModel):
    images: int = Field(default=0, ge=0)
    images_reclaimable: int = Field(default=0, ge=0)
    containers: int = Field(default=0, ge=0)
    volumes: int = Field(default=0, ge=0)
    cache: int = Field(default=0, ge=0)


class HostDiskPayload(BaseModel):
    """What the host sampler saw: one filesystem plus what Docker is holding."""

    path: str = "/"
    total: int = Field(ge=0)
    used: int = Field(ge=0)
    free: int = Field(ge=0)
    docker: HostDockerPayload | None = None


class HostSamplePayload(BaseModel):
    rx: int = Field(ge=0)
    tx: int = Field(ge=0)
    iface: str = ""
    boot_id: str = ""
    # Optional: an older sampler (or a host without Docker) sends only counters.
    disk: HostDiskPayload | None = None


def _pair(down: int, up: int) -> dict[str, int]:
    down, up = int(down or 0), int(up or 0)
    return {"down": down, "up": up, "total": down + up}


def _share(part: int, whole: int) -> float:
    return round(part / whole, 4) if whole else 0.0


def _labels(window_start: datetime, stamp: datetime, tz: Any, hourly: bool) -> list[str]:
    """Every bucket label in the window, so the chart has no holes."""
    key = "%m-%d %H:00" if hourly else "%m-%d"
    local_start = window_start.replace(tzinfo=timezone.utc).astimezone(tz)
    local_now = stamp.replace(tzinfo=timezone.utc).astimezone(tz)
    if hourly:
        cursor = local_start.replace(minute=0, second=0, microsecond=0)
        step = timedelta(hours=1)
    else:
        cursor = local_start.replace(hour=0, minute=0, second=0, microsecond=0)
        step = timedelta(days=1)
    out: list[str] = []
    while cursor <= local_now and len(out) < MAX_SERIES_POINTS:
        out.append(cursor.strftime(key))
        cursor += step
    return out


@router.get("", response_model=TrafficOverviewOut)
async def traffic_overview(
    days: int = 30,
    bucket: str = "auto",
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_config),
    runtimes: Any = Depends(get_runtimes),
    _user: str = Depends(current_user),
) -> dict[str, Any]:
    """Everything the traffic page needs, in one request."""
    days = max(1, min(400, int(days or 30)))
    tz = zone(settings.traffic_timezone)
    stamp = now()
    record = await load_traffic(db)
    start, end = cycle_window(int(record["reset_day"]), stamp, tz)
    window_start = stamp - timedelta(days=days)
    hourly = bucket == "hour" or (bucket == "auto" and days <= 3)
    key_format = "%m-%d %H:00" if hourly else "%m-%d"

    async with db.read() as session:
        lifetime = (
            await session.execute(
                select(
                    func.coalesce(func.sum(TrafficBucket.down_bytes), 0),
                    func.coalesce(func.sum(TrafficBucket.up_bytes), 0),
                )
            )
        ).one()
        cycle = (
            await session.execute(
                select(
                    func.coalesce(func.sum(TrafficBucket.down_bytes), 0),
                    func.coalesce(func.sum(TrafficBucket.up_bytes), 0),
                ).where(TrafficBucket.bucket >= start)
            )
        ).one()
        window = (
            await session.execute(
                select(
                    func.coalesce(func.sum(TrafficBucket.down_bytes), 0),
                    func.coalesce(func.sum(TrafficBucket.up_bytes), 0),
                ).where(TrafficBucket.bucket >= window_start)
            )
        ).one()
        by_account: dict[int, tuple[int, int]] = {}
        for account_id, down, up in (
            await session.execute(
                select(
                    TrafficBucket.account_id,
                    func.coalesce(func.sum(TrafficBucket.down_bytes), 0),
                    func.coalesce(func.sum(TrafficBucket.up_bytes), 0),
                )
                .where(TrafficBucket.bucket >= start)
                .group_by(TrafficBucket.account_id)
            )
        ).all():
            by_account[int(account_id)] = (int(down or 0), int(up or 0))
        by_route: dict[int, tuple[int, int]] = {}
        for route_id, down, up in (
            await session.execute(
                select(
                    TrafficBucket.route_id,
                    func.coalesce(func.sum(TrafficBucket.down_bytes), 0),
                    func.coalesce(func.sum(TrafficBucket.up_bytes), 0),
                )
                .where(TrafficBucket.bucket >= start)
                .group_by(TrafficBucket.route_id)
            )
        ).all():
            by_route[int(route_id)] = (int(down or 0), int(up or 0))
        series_rows = (
            await session.execute(
                select(
                    TrafficBucket.bucket,
                    TrafficBucket.down_bytes,
                    TrafficBucket.up_bytes,
                ).where(TrafficBucket.bucket >= window_start)
            )
        ).all()
        accounts = (await session.execute(select(Account.id, Account.phone, Account.username, Account.first_name, Account.last_name))).all()
        routes = (
            await session.execute(
                select(Route.id, Route.account_id, Folder.title, Destination.title, Destination.username)
                .join(Folder, Folder.id == Route.folder_id, isouter=True)
                .join(Destination, Destination.id == Route.destination_id, isouter=True)
            )
        ).all()

    points: dict[str, list[int]] = {}
    for row in series_rows:
        label = row.bucket.replace(tzinfo=timezone.utc).astimezone(tz).strftime(key_format)
        slot = points.setdefault(label, [0, 0])
        slot[0] += int(row.down_bytes or 0)
        slot[1] += int(row.up_bytes or 0)

    series = []
    for label in _labels(window_start, stamp, tz, hourly):
        down, up = points.get(label, [0, 0])
        series.append({"label": label, "down": down, "up": up, "total": down + up})

    project_cycle = _pair(cycle[0], cycle[1])
    host_cycle = await host_usage(db, start)
    host_lifetime = await host_usage(db, None)
    offset = offset_for(record, start)
    host_total = max(0, int(host_cycle["down"]) + int(host_cycle["up"]) + offset)
    host_available = bool(host_lifetime["samples"])

    names = {
        row.id: (
            (row.first_name or "") + (" " + row.last_name if row.last_name else "")
        ).strip()
        or (row.username or row.phone)
        for row in accounts
    }
    route_names = {}
    for row in routes:
        folder_title = row[2] or ""
        dest_title = row[3] or ""
        label = " ".join(
            part for part in (folder_title, "→" if folder_title and dest_title else "", dest_title) if part
        ).strip()
        route_names[row.id] = {
            "name": label or "规则 " + str(row.id),
            "account_id": row.account_id,
            "username": row[4],
        }

    account_rows = []
    for account_id, (down, up) in sorted(by_account.items(), key=lambda item: -(item[1][0] + item[1][1])):
        total = int(down) + int(up)
        account_rows.append(
            {
                "id": int(account_id),
                "name": names.get(int(account_id), "账号 " + str(account_id)),
                **_pair(down, up),
                "share": _share(total, project_cycle["total"]),
            }
        )
    route_rows = []
    for route_id, (down, up) in sorted(by_route.items(), key=lambda item: -(item[1][0] + item[1][1])):
        meta = route_names.get(int(route_id))
        total = int(down) + int(up)
        route_rows.append(
            {
                "id": int(route_id),
                "name": meta["name"] if meta else ("未归属（缩略图 / 预览 / 测速）" if int(route_id) == 0 else "已删除的规则 " + str(route_id)),
                "account_id": meta["account_id"] if meta else None,
                **_pair(down, up),
                "share": _share(total, project_cycle["total"]),
            }
        )

    direction = record["quota_direction"]
    basis = "host" if host_available else "project"
    used = quota_used(host_cycle["down"], host_cycle["up"], direction) if host_available else quota_used(project_cycle["down"], project_cycle["up"], direction)
    used = max(0, used + offset)
    quota_bytes = int(record["quota_bytes"])
    # "Other software" is measured host bytes minus this project's share. The calibration
    # offset is deliberately left out: it stands for traffic the meter never saw (before the
    # sampler was installed or a vendor-panel correction), not for another program on the box.
    host_measured = int(host_cycle["down"]) + int(host_cycle["up"])
    other = max(0, host_measured - project_cycle["total"]) if host_available else 0
    disk_info = await disk_probe.usage(settings)
    host_disk_info = await host_disk(db)

    return {
        "updated_at": utc_iso(stamp),
        "cycle": {
            "start": utc_iso(start),
            "end": utc_iso(end),
            "reset_day": int(record["reset_day"]),
            "timezone": settings.traffic_timezone,
        },
        "totals": {
            "cycle": project_cycle,
            "lifetime": _pair(lifetime[0], lifetime[1]),
            "window": {**_pair(window[0], window[1]), "days": days, "bucket": "hour" if hourly else "day"},
        },
        "quota": {
            "bytes": quota_bytes,
            "direction": direction,
            "used": used,
            "ratio": _share(used, quota_bytes),
            "basis": basis,
            "calibrated_at": record["calibrated_at"] or None,
            "offset": offset,
            # Pace, not total: the same 30% is fine on day 27 and alarming on day 2.
            "forecast": forecast(used, quota_bytes, start, end, stamp),
        },
        "host": {
            "available": host_available,
            "stale": bool(host_cycle["stale"]),
            "last_sample_at": utc_iso(host_cycle["last_sample_at"]),
            "iface": host_cycle["iface"],
            "cycle": {
                "down": int(host_cycle["down"]),
                "up": int(host_cycle["up"]),
                "measured": int(host_cycle["down"]) + int(host_cycle["up"]),
                "offset": offset,
                "total": host_total,
            },
            "lifetime": _pair(host_lifetime["down"], host_lifetime["up"]),
        },
        "disk": {
            **disk_info,
            "host": {
                **host_disk_info,
                "last_sample_at": utc_iso(host_disk_info["last_sample_at"]),
            },
        },
        "other": other,
        "accounts": account_rows,
        "routes": route_rows,
        "series": series,
        "meter": {
            "pending": int(getattr(getattr(runtimes, "meter", None), "pending", lambda: 0)()),
            "flush_seconds": settings.traffic_flush_seconds,
            "retention_days": settings.traffic_retention_days,
        },
    }


@router.put("/settings", response_model=TrafficSettingsOut)
async def update_traffic_settings(
    payload: TrafficSettingsPayload,
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_config),
    _user: str = Depends(current_user),
) -> dict[str, Any]:
    """Quota, billing direction and the day the provider resets it."""
    if payload.quota_direction not in DIRECTIONS:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="unknown quota direction")
    record = await load_traffic(db)
    record["quota_bytes"] = int(round(max(0.0, payload.quota_gb) * GB))
    record["quota_direction"] = payload.quota_direction
    record["reset_day"] = int(payload.reset_day)
    # A new reset day moves the cycle, so an offset from the old one must not follow.
    start, _end = cycle_window(record["reset_day"], now(), zone(settings.traffic_timezone))
    if record.get("offset_cycle") and record["offset_cycle"] != start.isoformat():
        record["offset_bytes"] = 0
        record["offset_cycle"] = ""
    saved = await save_traffic(db, record)
    return {"ok": True, "quota_gb": round(saved["quota_bytes"] / GB, 3), **saved}


@router.post("/calibrate", response_model=CalibrateOut)
async def calibrate_host(
    payload: CalibratePayload,
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_config),
    _user: str = Depends(current_user),
) -> dict[str, Any]:
    """Correct the sampler with what the provider's panel says.

    The difference is stored as an offset for this cycle only, so history stays
    exactly as measured and a new cycle starts from zero again.
    """
    stamp = now()
    record = await load_traffic(db)
    start, _end = cycle_window(int(record["reset_day"]), stamp, zone(settings.traffic_timezone))
    usage = await host_usage(db, start)
    if not usage["samples"]:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail="no host samples yet: install scripts/host-traffic.sh first",
        )
    measured = int(usage["down"]) + int(usage["up"])
    target = int(round(max(0.0, payload.host_total_gb) * GB))
    record["offset_bytes"] = target - measured
    record["offset_cycle"] = start.isoformat()
    record["calibrated_at"] = utc_iso(stamp)
    await save_traffic(db, record)
    return {"ok": True, "measured": measured, "target": target, "offset": record["offset_bytes"]}


@router.post("/host", response_model=HostSampleOut)
async def push_host_sample(
    payload: HostSamplePayload,
    request: Request,
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_config),
) -> dict[str, Any]:
    """Receives one reading of the host interface counters.

    Authenticated with METRICS_TOKEN: the sampler runs as root on the host and has
    no session. An unset token keeps the endpoint invisible, like /metrics.
    """
    token = settings.metrics_token
    if not token:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="not found")
    supplied = request.headers.get("authorization", "")
    if supplied.lower().startswith("bearer "):
        supplied = supplied[7:]
    supplied = supplied or request.query_params.get("token", "")
    if not secrets.compare_digest(supplied, token):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="forbidden")
    sample = await record_sample(
        db,
        payload.rx,
        payload.tx,
        iface=payload.iface,
        boot_id=payload.boot_id,
        disk=payload.disk.model_dump() if payload.disk is not None else None,
    )
    return {"ok": True, **sample, "taken_at": utc_iso(sample["taken_at"])}
