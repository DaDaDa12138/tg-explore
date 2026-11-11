"""Prometheus exposition for the few numbers that are worth alerting on.

The diagnostics page answers "what is happening now" for a human; this answers
"has anything been broken for an hour" for Prometheus. It is deliberately small:
queue depth, account health, source health and 24h delivery outcomes. Every value
is read from SQLite plus the live runtimes, so scraping costs one connection and
no Telegram traffic.

`GET /metrics` is disabled (404) unless `METRICS_TOKEN` is set, and requires that
token as `Authorization: Bearer <token>` or `?token=`.
"""
from __future__ import annotations

import logging
from datetime import timedelta
from typing import Any, Iterable

from sqlalchemy import func, select

from app.db.models import (
    D_FAILED,
    D_PENDING,
    D_SENDING,
    D_SENT,
    Account,
    Delivery,
    Route,
    Source,
    TrafficBucket,
)
from app.db.session import Database
from app.obs import disk as disk_probe
from app.traffic_store import (
    cycle_window,
    forecast,
    host_usage,
    load_traffic,
    offset_for,
    quota_used,
    zone,
)
from app.utils import now

log = logging.getLogger(__name__)

HELP = {
    "tgcopy_up": "1 when the application is serving requests.",
    "tgcopy_account_online": "1 when the Telegram account is connected.",
    "tgcopy_account_paused": "1 when the account is paused by the operator.",
    "tgcopy_account_flood_seconds": "Seconds left on the account's Telegram flood window.",
    "tgcopy_accounts_online": "Accounts currently online.",
    "tgcopy_accounts_total": "Accounts known to the instance.",
    "tgcopy_queue": "Deliveries in each queue state for enabled rules.",
    "tgcopy_queue_oldest_seconds": "How late the most overdue claimable delivery of an enabled rule is, in seconds.",
    "tgcopy_queue_waiting": "Deliveries of enabled rules that exist but are not claimable yet (recheck or backoff).",
    "tgcopy_deliveries_24h": "Deliveries that reached each final state in the last 24 hours.",
    "tgcopy_sources": "Sources in each health state.",
    "tgcopy_routes_enabled": "Forwarding rules that are enabled.",
    "tgcopy_traffic_cycle_bytes": "Bytes this project moved in the current billing cycle.",
    "tgcopy_host_traffic_cycle_bytes": "Bytes the whole host moved in the current billing cycle.",
    "tgcopy_traffic_quota_ratio": "Share of the configured traffic quota already used.",
    "tgcopy_traffic_forecast_ratio": "Where the cycle ends up at the current pace, as a share of the quota.",
    "tgcopy_traffic_pending_buckets": "Hourly buckets waiting to be written to SQLite.",
    "tgcopy_disk_volume_used_bytes": "Bytes used on the filesystem that holds the data volume.",
    "tgcopy_disk_volume_free_bytes": "Bytes free on the filesystem that holds the data volume.",
    "tgcopy_disk_volume_ratio": "Share of that filesystem already used.",
    "tgcopy_disk_project_bytes": "Bytes this project keeps on disk, by kind.",
}
KIND = {"tgcopy_up": "gauge"}


def _escape(value: str) -> str:
    return value.replace("\\", r"\\").replace('"', r"\"").replace("\n", r"\n")


def _series(name: str, value: float | int, labels: dict[str, Any] | None = None) -> str:
    if not labels:
        return f"{name} {value}"
    inner = ",".join(f'{key}="{_escape(str(raw))}"' for key, raw in labels.items())
    return f"{name}{{{inner}}} {value}"


def _block(name: str, lines: Iterable[str]) -> list[str]:
    head = [f"# HELP {name} {HELP[name]}", f"# TYPE {name} {KIND.get(name, 'gauge')}"]
    return head + list(lines)


async def render(db: Database, runtimes: Any) -> str:
    """Build the exposition text for one scrape."""
    cutoff = now() - timedelta(hours=24)
    settings = getattr(runtimes, "settings", None)
    record = await load_traffic(db)
    cycle_start, cycle_end = cycle_window(
        int(record["reset_day"]), now(), zone(getattr(settings, "traffic_timezone", "Asia/Shanghai"))
    )
    async with db.read() as session:
        accounts = (await session.execute(select(Account).order_by(Account.id))).scalars().all()
        # Only rows of enabled rules: a rule the operator switched off keeps its queue
        # frozen on purpose, and a parked row must not page anyone at three in the morning.
        queue = dict(
            (
                await session.execute(
                    select(Delivery.status, func.count(Delivery.id))
                    .join(Route, Route.id == Delivery.route_id)
                    .where(Route.enabled.is_(True))
                    .group_by(Delivery.status)
                )
            ).all()
        )
        # Only work that is due counts as backlog. A comment thread parks its row
        # with next_attempt_at twenty minutes out while it waits for the comments to
        # settle, and a retry parks it for its backoff: both used to be reported as
        # "the oldest pending message", so tgcopy_queue_oldest_seconds sat at 1902 s
        # with zero claimable rows and the stuck-queue alert fired on a healthy rule.
        overdue = (
            await session.execute(
                select(func.min(Delivery.next_attempt_at))
                .join(Route, Route.id == Delivery.route_id)
                .where(
                    Delivery.status == D_PENDING,
                    Route.enabled.is_(True),
                    Delivery.next_attempt_at <= now(),
                )
            )
        ).scalar_one_or_none()
        waiting = (
            await session.execute(
                select(func.count(Delivery.id))
                .join(Route, Route.id == Delivery.route_id)
                .where(
                    Delivery.status == D_PENDING,
                    Route.enabled.is_(True),
                    Delivery.next_attempt_at > now(),
                )
            )
        ).scalar_one()
        recent = dict(
            (
                await session.execute(
                    select(Delivery.status, func.count(Delivery.id))
                    .where(Delivery.updated_at >= cutoff, Delivery.status.in_((D_SENT, D_FAILED)))
                    .group_by(Delivery.status)
                )
            ).all()
        )
        enabled_sources = (
            await session.execute(
                select(func.count(Source.id)).where(Source.enabled.is_(True))
            )
        ).scalar_one()
        unreadable = (
            await session.execute(
                select(func.count(Source.id)).where(
                    Source.enabled.is_(True), Source.unreadable.is_(True)
                )
            )
        ).scalar_one()
        disabled_sources = (
            await session.execute(
                select(func.count(Source.id)).where(Source.enabled.is_(False))
            )
        ).scalar_one()
        routes_enabled = (
            await session.execute(select(func.count(Route.id)).where(Route.enabled.is_(True)))
        ).scalar_one()
        cycle_down, cycle_up = (
            await session.execute(
                select(
                    func.coalesce(func.sum(TrafficBucket.down_bytes), 0),
                    func.coalesce(func.sum(TrafficBucket.up_bytes), 0),
                ).where(TrafficBucket.bucket >= cycle_start)
            )
        ).one()

    out: list[str] = []
    out += _block("tgcopy_up", [_series("tgcopy_up", 1)])

    online = sum(1 for account in accounts if _online(runtimes, account.id))
    out += _block("tgcopy_accounts_total", [_series("tgcopy_accounts_total", len(accounts))])
    out += _block("tgcopy_accounts_online", [_series("tgcopy_accounts_online", online)])

    online_lines = []
    paused_lines = []
    flood_lines = []
    for account in accounts:
        labels = {"account": account.id, "name": account.display_name}
        online_lines.append(_series("tgcopy_account_online", 1 if _online(runtimes, account.id) else 0, labels))
        paused_lines.append(
            _series("tgcopy_account_paused", 1 if getattr(_runtime(runtimes, account.id), "paused", account.paused) else 0, labels)
        )
        flood_lines.append(
            _series("tgcopy_account_flood_seconds", _flood_seconds(runtimes, account.id), labels)
        )
    out += _block("tgcopy_account_online", online_lines or [_series("tgcopy_account_online", 0, {"account": "none", "name": "none"})])
    out += _block("tgcopy_account_paused", paused_lines or [_series("tgcopy_account_paused", 0, {"account": "none", "name": "none"})])
    out += _block(
        "tgcopy_account_flood_seconds",
        flood_lines or [_series("tgcopy_account_flood_seconds", 0, {"account": "none", "name": "none"})],
    )

    out += _block(
        "tgcopy_queue",
        [_series("tgcopy_queue", queue.get(state, 0), {"status": state}) for state in (D_PENDING, D_SENDING, D_SENT, D_FAILED)],
    )
    age = 0.0
    if overdue is not None:
        age = max(0.0, (now() - overdue).total_seconds())
    out += _block("tgcopy_queue_oldest_seconds", [_series("tgcopy_queue_oldest_seconds", round(age, 1))])
    # Rows that exist but are not claimable yet (comment-thread recheck, retry
    # backoff). Kept separate so "nothing is stuck" does not hide a growing pile.
    out += _block("tgcopy_queue_waiting", [_series("tgcopy_queue_waiting", int(waiting or 0))])

    out += _block(
        "tgcopy_deliveries_24h",
        [_series("tgcopy_deliveries_24h", recent.get(state, 0), {"status": state}) for state in (D_SENT, D_FAILED)],
    )

    out += _block(
        "tgcopy_sources",
        [
            _series("tgcopy_sources", enabled_sources - unreadable, {"state": "readable"}),
            _series("tgcopy_sources", unreadable, {"state": "unreadable"}),
            _series("tgcopy_sources", disabled_sources, {"state": "disabled"}),
        ],
    )
    out += _block("tgcopy_routes_enabled", [_series("tgcopy_routes_enabled", routes_enabled)])

    host = await host_usage(db, cycle_start)
    offset = offset_for(record, cycle_start)
    quota_bytes = int(record["quota_bytes"])
    used = quota_used(int(cycle_down), int(cycle_up), record["quota_direction"]) + offset
    meter = getattr(runtimes, "meter", None)
    out += _block(
        "tgcopy_traffic_cycle_bytes",
        [
            _series("tgcopy_traffic_cycle_bytes", int(cycle_down), {"direction": "down"}),
            _series("tgcopy_traffic_cycle_bytes", int(cycle_up), {"direction": "up"}),
        ],
    )
    out += _block(
        "tgcopy_host_traffic_cycle_bytes",
        [
            _series("tgcopy_host_traffic_cycle_bytes", int(host["down"]), {"direction": "down"}),
            _series("tgcopy_host_traffic_cycle_bytes", int(host["up"]), {"direction": "up"}),
        ],
    )
    out += _block(
        "tgcopy_traffic_quota_ratio",
        [_series("tgcopy_traffic_quota_ratio", round(max(0.0, used / quota_bytes), 4) if quota_bytes else 0.0)],
    )
    pace = forecast(used, quota_bytes, cycle_start, cycle_end, now())
    out += _block(
        "tgcopy_traffic_forecast_ratio",
        [_series("tgcopy_traffic_forecast_ratio", float(pace["ratio"]) if pace else 0.0)],
    )
    out += _block(
        "tgcopy_traffic_pending_buckets",
        [_series("tgcopy_traffic_pending_buckets", meter.pending() if meter is not None else 0)],
    )

    if settings is not None:
        try:
            footprint = await disk_probe.usage(settings)
        except Exception:  # a scrape must never fail because of a disk walk
            log.debug("disk usage unavailable for metrics", exc_info=True)
        else:
            space = footprint["volume"]
            out += _block("tgcopy_disk_volume_used_bytes", [_series("tgcopy_disk_volume_used_bytes", int(space["used"]))])
            out += _block("tgcopy_disk_volume_free_bytes", [_series("tgcopy_disk_volume_free_bytes", int(space["free"]))])
            out += _block("tgcopy_disk_volume_ratio", [_series("tgcopy_disk_volume_ratio", float(space["percent"]))])
            out += _block(
                "tgcopy_disk_project_bytes",
                [
                    _series("tgcopy_disk_project_bytes", int(item["bytes"]), {"kind": item["key"]})
                    for item in footprint["project"]["categories"]
                ],
            )
    return "\n".join(out) + "\n"


def _runtime(runtimes: Any, account_id: int) -> Any:
    getter = getattr(runtimes, "get", None)
    return getter(account_id) if getter is not None else None


def _online(runtimes: Any, account_id: int) -> bool:
    runtime = _runtime(runtimes, account_id)
    return bool(runtime is not None and getattr(runtime, "client", None) is not None)


def _flood_seconds(runtimes: Any, account_id: int) -> int:
    runtime = _runtime(runtimes, account_id)
    if runtime is None:
        return 0
    throttled = getattr(runtime, "throttled_for", None)
    if throttled is None:
        return 0
    return max(0, int(throttled()))
