"""Dashboard statistics, delivery inspection and log tail."""
from __future__ import annotations

import csv
import io
import math
from datetime import timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, Response, status
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from telethon import errors

from app.api.deps import current_user, get_db, get_runtimes
from app.api.schemas import (
    DeliveryActionOut,
    DeliveryOut,
    DeliveryPageOut,
    DeliveryReasonsOut,
    LogRecordOut,
    RetryOut,
    StatsOut,
)
from app.db.models import (
    D_FAILED,
    D_PENDING,
    D_SENDING,
    D_SENT,
    D_SKIPPED,
    Delivery,
    Destination,
    Route,
    Source,
)
from app.db.session import Database
from app.obs import logbuffer
from app.pipeline.transform import DEFAULT_TZ
from app.telegram import thumbs
from app.telegram.runtime import RuntimeManager
from app.utils import now, utc_iso

router = APIRouter(prefix="/api", tags=["stats"])

# Statuses the operator can filter the delivery list by.
STATUS_VALUES = (D_PENDING, D_SENDING, D_SENT, D_FAILED, D_SKIPPED)

STATUS_LABELS = {
    D_PENDING: "排队中",
    D_SENDING: "发送中",
    D_SENT: "已发送",
    D_FAILED: "失败",
    D_SKIPPED: "已跳过",
}
STRATEGY_LABELS = {"forward": "转发", "copy": "复制", "reupload": "重传"}
ORIGIN_LABELS = {"live": "实时", "catchup": "补偿", "backfill": "补历史"}
CSV_LIMIT = 50000


def _reason_code(error: str | None) -> str:
    """The stable key of an error string: its leading CODE, else the sentence itself.

    The queue writes failures as "PROTECTED: 目标频道禁止转发", "FILTERED: …" or a plain
    sentence ("source post and comments no longer exist"). Counting the whole string
    would split "FILTERED: 540px" and "FILTERED: 720px" into two buckets, and the
    operator wants "why did this rule lose 40 messages", not a histogram of pixels.
    """
    text = (error or "").strip()
    if not text:
        return "unknown"
    head, sep, _rest = text.partition(": ")
    if sep and head and head == head.upper() and 0 < len(head) <= 32:
        return head
    return text[:60]


def _lookup(mapping: dict, account_id: int | None, channel_id: int):
    """Channel lookup keyed by (account, channel).

    Two accounts can subscribe to the very same channel, so a bare channel id is
    ambiguous. Falling back to the bare key keeps rows whose rule was deleted
    readable instead of showing 「未知来源」.
    """
    if (account_id, channel_id) in mapping:
        return mapping[(account_id, channel_id)]
    return mapping.get((None, channel_id))


def _serialise_delivery(
    row: Delivery,
    source_titles: dict,
    destinations: dict,
    route_account: dict[int, int] | None = None,
) -> dict:
    """One delivery as the operator sees it: channel names, never raw message ids."""
    account_id = (route_account or {}).get(row.route_id)
    destination = _lookup(destinations, account_id, row.dst_channel_id)
    thread = row.thread_json or {}
    return {
        "id": row.id,
        "route_id": row.route_id,
        "account_id": account_id,
        "source_title": _lookup(source_titles, account_id, row.src_channel_id) or "未知来源",
        "destination_title": destination.title if destination else "未知目标",
        "destination_username": destination.username if destination else None,
        "status": row.status,
        "strategy": row.strategy,
        "origin": row.origin,
        "attempts": row.attempts,
        "error": row.error,
        "preview": row.preview,
        "next_attempt_at": utc_iso(row.next_attempt_at),
        "sent_at": utc_iso(row.sent_at),
        "received_at": utc_iso(row.received_at),
        # A comment thread is queued for later on purpose (the discussion fills up
        # after the post) and looked at a second time once it has been sent. Both
        # look like a stuck pending row otherwise.
        "thread": bool(row.thread_json),
        "recheck": int(thread.get("checks") or 0),
        # Where the post came from, so the detail drawer can link to it and ask for
        # its thumbnail. The list view shows names, but a link needs the ids.
        "src_channel_id": row.src_channel_id,
        "src_msg_id": row.src_msg_id,
        "dst_channel_id": row.dst_channel_id,
        "dst_msg_ids": list(row.dst_msg_ids or []),
        "media": row.media_kind,
        # How far a comment thread got: posted, the last comment id sent, and how
        # many albums are done. A thread that sits at done=0 for an hour is stuck.
        "thread_progress": (
            {
                "posted": bool(thread.get("posted")),
                "upto": int(thread.get("upto") or 0),
                "done": int(thread.get("done") or 0),
            }
            if row.thread_json
            else None
        ),
        # What this delivery cost, meter-measured payload bytes (see docs/ui.md on
        # why the provider panel will be a few percent higher).
        "down_bytes": int(row.down_bytes or 0),
        "up_bytes": int(row.up_bytes or 0),
        # Why a post arrived late: the wait in the queue (received_at -> first claim)
        # is a different problem from the transfer itself (busy_ms, the time actually
        # spent sending, retries included, backoff excluded).
        "first_claim_at": utc_iso(row.first_claim_at),
        "started_at": utc_iso(row.started_at),
        "busy_ms": int(row.busy_ms or 0),
    }


def _local(value, tz: ZoneInfo):
    """Stored datetimes are naive-but-UTC; render them in the operator's zone."""
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc).astimezone(tz)


def _hour_key(value, tz: ZoneInfo) -> str | None:
    local = _local(value, tz)
    return local.strftime("%H:00") if local is not None else None


def _series(rows: list[tuple[str, Any, Any, Any]], tz: ZoneInfo) -> list[dict[str, Any]]:
    """24 hourly buckets ending with the current hour, oldest first."""
    buckets: dict[str, dict[str, Any]] = {}
    end = now().replace(minute=0, second=0, microsecond=0)
    for offset in range(23, -1, -1):
        label = _hour_key(end - timedelta(hours=offset), tz)
        buckets[label] = {"hour": label, "sent": 0, "failed": 0}
    for status_value, sent_at, _received_at, updated_at, *_rest in rows:
        if status_value not in (D_SENT, D_FAILED):
            continue
        label = _hour_key(sent_at if status_value == D_SENT else updated_at, tz)
        if label in buckets:
            buckets[label]["sent" if status_value == D_SENT else "failed"] += 1
    return list(buckets.values())


def _median(samples: list[float]) -> float:
    middle = len(samples) // 2
    return samples[middle] if len(samples) % 2 else (samples[middle - 1] + samples[middle]) / 2


def _percentile(samples: list[float], fraction: float) -> float:
    index = min(len(samples) - 1, max(0, math.ceil(len(samples) * fraction) - 1))
    return samples[index]


def _latency(rows: list[tuple[str, Any, Any, Any, Any]]) -> dict[str, float | None]:
    """End-to-end delivery latency, plus the split between queueing and transfer.

    The headline is "source posted -> message is live in the target", because that is
    what the operator actually waits for; a message can sit ten minutes behind a
    1.6 GB album and then upload in two seconds. The mean is useless here (a few rows
    retried for hours drag it into the minutes), so it is reported as median + p95.
    The queue half uses the *first* claim, not the last: started_at is rewritten on
    every retry, so a row that failed three times would otherwise look like it waited
    ten seconds. The transfer half prefers busy_ms, which excludes the backoff between
    attempts; rows written before that column existed fall back to started_at.
    """
    end: list[float] = []
    transfer: list[float] = []
    queue: list[float] = []
    for status_value, sent_at, received_at, _updated_at, started_at, first_claim_at, busy_ms in rows:
        if status_value != D_SENT or sent_at is None or received_at is None:
            continue
        end.append(max(0.0, (sent_at - received_at).total_seconds()))
        claimed = first_claim_at or started_at
        if claimed is not None:
            queue.append(max(0.0, (claimed - received_at).total_seconds()))
        if busy_ms:
            transfer.append(max(0.0, float(busy_ms) / 1000.0))
        elif started_at is not None:
            transfer.append(max(0.0, (sent_at - started_at).total_seconds()))
    if not end:
        return {
            "avg": None,
            "median": None,
            "p95": None,
            "transfer_median": None,
            "queue_median": None,
        }
    end.sort()
    transfer.sort()
    queue.sort()
    return {
        "avg": round(sum(end) / len(end), 2),
        "median": round(_median(end), 2),
        "p95": round(_percentile(end, 0.95), 2),
        "transfer_median": round(_median(transfer), 2) if transfer else None,
        "queue_median": round(_median(queue), 2) if queue else None,
    }


@router.get("/stats", response_model=StatsOut)
async def stats(account_id: int | None = None, db: Database = Depends(get_db), _user=Depends(current_user)):
    since = now() - timedelta(hours=24)
    async with db.read() as session:
        delivery_query = select(Delivery.status, func.count(Delivery.id)).group_by(Delivery.status)
        if account_id is not None:
            delivery_query = delivery_query.join(Route, Route.id == Delivery.route_id).where(
                Route.account_id == account_id
            )
        counts = {row[0]: row[1] for row in (await session.execute(delivery_query)).all()}

        sent_24h_query = select(func.count(Delivery.id)).where(Delivery.status == D_SENT, Delivery.sent_at >= since)
        failed_24h_query = select(func.count(Delivery.id)).where(Delivery.status == D_FAILED, Delivery.updated_at >= since)
        window_query = select(
            Delivery.status,
            Delivery.sent_at,
            Delivery.received_at,
            Delivery.updated_at,
            Delivery.started_at,
            Delivery.first_claim_at,
            Delivery.busy_ms,
        ).where(or_(Delivery.sent_at >= since, Delivery.updated_at >= since))
        if account_id is not None:
            sent_24h_query = sent_24h_query.join(Route, Route.id == Delivery.route_id).where(
                Route.account_id == account_id
            )
            failed_24h_query = failed_24h_query.join(Route, Route.id == Delivery.route_id).where(
                Route.account_id == account_id
            )
            window_query = window_query.join(Route, Route.id == Delivery.route_id).where(
                Route.account_id == account_id
            )
        sent_24h = await session.scalar(sent_24h_query) or 0
        failed_24h = await session.scalar(failed_24h_query) or 0
        window_rows = (await session.execute(window_query)).all()

        sources_query = select(func.count(Source.id))
        routes_query = select(func.count(Route.id))
        destinations_query = select(func.count(Destination.id))
        if account_id is not None:
            sources_query = sources_query.where(Source.account_id == account_id)
            routes_query = routes_query.where(Route.account_id == account_id)
            destinations_query = destinations_query.where(Destination.account_id == account_id)
        sources = await session.scalar(sources_query) or 0
        routes = await session.scalar(routes_query) or 0
        destinations = await session.scalar(destinations_query) or 0

        recent_query = select(Delivery).order_by(Delivery.id.desc()).limit(20)
        if account_id is not None:
            recent_query = recent_query.join(Route, Route.id == Delivery.route_id).where(
                Route.account_id == account_id
            )
        recent = (await session.scalars(recent_query)).all()

        # Grouped per account as well: two accounts may post into the same channel.
        per_destination_query = (
            select(Route.account_id, Delivery.dst_channel_id, Delivery.status, func.count(Delivery.id))
            .join(Route, Route.id == Delivery.route_id)
            .group_by(Route.account_id, Delivery.dst_channel_id, Delivery.status)
        )
        if account_id is not None:
            per_destination_query = per_destination_query.where(Route.account_id == account_id)
        per_destination: dict[tuple[int | None, int], dict[str, int]] = {}
        for owner, channel_id, status_value, count in (await session.execute(per_destination_query)).all():
            per_destination.setdefault((owner, channel_id), {})[status_value] = count

        # Channel ids are meaningless to the operator; show the names instead.
        # Filtered by account too, so a second account never pulls the whole table in.
        source_query = select(Source)
        destination_query = select(Destination)
        route_account_query = select(Route.id, Route.account_id)
        if account_id is not None:
            source_query = source_query.where(Source.account_id == account_id)
            destination_query = destination_query.where(Destination.account_id == account_id)
            route_account_query = route_account_query.where(Route.account_id == account_id)
        source_titles = {
            (row.account_id, row.channel_id): row.title for row in (await session.scalars(source_query)).all()
        }
        # NB: do not reuse the name "destinations" — it already holds the count above.
        destination_rows = {
            (row.account_id, row.channel_id): row for row in (await session.scalars(destination_query)).all()
        }
        route_account = dict((await session.execute(route_account_query)).all())

    tz = ZoneInfo(DEFAULT_TZ)
    latency = _latency(window_rows)
    attempts = sent_24h + failed_24h
    return {
        "queue": {
            "pending": counts.get(D_PENDING, 0),
            "sending": counts.get(D_SENDING, 0),
            "sent": counts.get(D_SENT, 0),
            "failed": counts.get(D_FAILED, 0),
            "skipped": counts.get(D_SKIPPED, 0),
        },
        "sent_24h": sent_24h,
        "failed_24h": failed_24h,
        "success_rate_24h": round(sent_24h / attempts, 4) if attempts else None,
        "avg_latency_seconds": latency["avg"],
        "median_latency_seconds": latency["median"],
        "p95_latency_seconds": latency["p95"],
        "transfer_median_seconds": latency["transfer_median"],
        "queue_median_seconds": latency["queue_median"],
        "series": _series(window_rows, tz),
        "sources": sources,
        "routes": routes,
        "destinations": destinations,
        "per_destination": [
            {
                "channel_id": channel_id,
                "account_id": owner,
                "title": (item.title if (item := _lookup(destination_rows, owner, channel_id)) else str(channel_id)),
                **values,
            }
            for (owner, channel_id), values in per_destination.items()
        ],
        "recent": [
            _serialise_delivery(row, source_titles, destination_rows, route_account) for row in recent
        ],
    }


async def _filtered_deliveries(
    session,
    *,
    status_filter: str | None,
    route_id: int | None,
    destination_id: int | None,
    origin: str | None,
    q: str | None,
    before_id: int | None,
    account_id: int | None = None,
    reason: str | None = None,
    source_id: int | None = None,
):
    """Shared filter set for the list view and the CSV export."""
    query = select(Delivery).order_by(Delivery.id.desc())
    if account_id is not None:
        # Deliveries only carry a channel id, which two accounts can share.
        query = query.where(Delivery.route_id.in_(select(Route.id).where(Route.account_id == account_id)))
    if status_filter:
        query = query.where(Delivery.status == status_filter)
    if route_id is not None:
        query = query.where(Delivery.route_id == route_id)
    if source_id is not None:
        # Historical fact, not derived from today's effective routes: the row
        # carries the Source.id it was enqueued for. Rows from before that
        # column existed (NULL) stay in the account-wide history only.
        query = query.where(Delivery.source_id == source_id)
    if origin:
        query = query.where(Delivery.origin == origin)
    if before_id:
        query = query.where(Delivery.id < before_id)
    if destination_id is not None:
        destination = await session.get(Destination, destination_id)
        if destination is None:
            return None
        if account_id is not None and destination.account_id != account_id:
            return None
        query = query.where(Delivery.dst_channel_id == destination.channel_id)
    if q and q.strip():
        needle = f"%{q.strip()}%"
        source_ids = select(Source.channel_id).where(Source.title.ilike(needle))
        destination_ids = select(Destination.channel_id).where(Destination.title.ilike(needle))
        if account_id is not None:
            source_ids = source_ids.where(Source.account_id == account_id)
            destination_ids = destination_ids.where(Destination.account_id == account_id)
        # The post text is the other half of "where did this come from": an operator
        # looking for a video remembers what it said, not which channel carried it.
        query = query.where(
            or_(
                Delivery.src_channel_id.in_(source_ids),
                Delivery.dst_channel_id.in_(destination_ids),
                Delivery.preview.ilike(needle),
            )
        )
    if reason and reason.strip():
        # autoescape: a reason like "AD: 100%" must not turn into a wildcard.
        query = query.where(Delivery.error.startswith(reason.strip(), autoescape=True))
    return query


async def _channel_maps(session, account_id: int | None = None) -> tuple[dict, dict, dict]:
    """Title maps keyed by (account, channel), plus route → account."""
    source_query = select(Source)
    destination_query = select(Destination)
    route_query = select(Route.id, Route.account_id)
    if account_id is not None:
        # Two accounts can watch the same channel; keep the lookup table small.
        source_query = source_query.where(Source.account_id == account_id)
        destination_query = destination_query.where(Destination.account_id == account_id)
        route_query = route_query.where(Route.account_id == account_id)
    source_titles = {
        (row.account_id, row.channel_id): row.title for row in (await session.scalars(source_query)).all()
    }
    destinations = {
        (row.account_id, row.channel_id): row for row in (await session.scalars(destination_query)).all()
    }
    route_account = dict((await session.execute(route_query)).all())
    return source_titles, destinations, route_account


@router.get("/deliveries", response_model=DeliveryPageOut)
async def list_deliveries(
    status_filter: str | None = None,
    route_id: int | None = None,
    destination_id: int | None = None,
    origin: str | None = None,
    q: str | None = None,
    before_id: int | None = None,
    account_id: int | None = None,
    reason: str | None = None,
    source_id: int | None = None,
    limit: int = 50,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Newest first, cursor paginated. Returns items, has_more and the filter total."""
    limit = max(1, min(limit, 200))
    async with db.read() as session:
        if source_id is not None:
            source = await session.get(Source, source_id)
            if source is None or (account_id is not None and source.account_id != account_id):
                raise HTTPException(status_code=404, detail="source not found")
            if account_id is None:
                account_id = source.account_id
        query = await _filtered_deliveries(
            session,
            status_filter=status_filter,
            route_id=route_id,
            destination_id=destination_id,
            origin=origin,
            q=q,
            before_id=before_id,
            account_id=account_id,
            reason=reason,
            source_id=source_id,
        )
        if query is None:
            return {"items": [], "has_more": False, "total": 0}
        total = int(
            (await session.scalar(select(func.count()).select_from(query.order_by(None).subquery()))) or 0
        )
        rows = (await session.scalars(query.limit(limit + 1))).all()
        has_more = len(rows) > limit
        rows = rows[:limit]
        # Channel ids are meaningless to the operator; show the names instead.
        source_titles, destinations, route_account = await _channel_maps(session, account_id)
        return {
            "items": [
                _serialise_delivery(row, source_titles, destinations, route_account) for row in rows
            ],
            "has_more": has_more,
            "total": total,
        }


@router.get("/deliveries/reasons", response_model=DeliveryReasonsOut)
async def delivery_reasons(
    days: int = 7,
    account_id: int | None = None,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Why deliveries did not go out, grouped by error code.

    The list view shows one row at a time; the operator's actual question is
    "this rule lost forty messages this week — why?". Counting by `_reason_code()`
    answers it without reading forty error strings.
    """
    days = max(1, min(days, 90))
    cutoff = now() - timedelta(days=days)
    async with db.read() as session:
        query = select(Delivery.status, Delivery.error, Delivery.route_id, Delivery.updated_at).where(
            Delivery.status.in_((D_FAILED, D_SKIPPED)),
            Delivery.updated_at >= cutoff,
        )
        if account_id is not None:
            query = query.where(
                Delivery.route_id.in_(select(Route.id).where(Route.account_id == account_id))
            )
        rows = (await session.execute(query)).all()
    buckets: dict[tuple[str, str], dict[str, Any]] = {}
    for status_value, error, route_id, updated in rows:
        code = _reason_code(error)
        item = buckets.get((status_value, code))
        if item is None:
            item = {"code": code, "status": status_value, "count": 0, "sample": error, "routes": set(), "latest_at": updated}
            buckets[(status_value, code)] = item
        item["count"] += 1
        item["routes"].add(route_id)
        if updated is not None and (item["latest_at"] is None or updated > item["latest_at"]):
            item["latest_at"] = updated
            item["sample"] = error
    items = sorted(buckets.values(), key=lambda entry: -entry["count"])
    return {
        "days": days,
        "total": len(rows),
        "items": [
            {
                **{key: value for key, value in item.items() if key != "routes"},
                "routes": len(item["routes"]),
                "latest_at": utc_iso(item["latest_at"]),
            }
            for item in items
        ],
    }


@router.get("/deliveries/{delivery_id}", response_model=DeliveryOut)
async def get_delivery(
    delivery_id: int,
    account_id: int | None = None,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """One delivery for a scoped deep link; never reveals another account's row."""
    async with db.read() as session:
        row = await session.get(Delivery, delivery_id)
        if row is None:
            raise HTTPException(status_code=404, detail="投递不存在")
        if account_id is not None:
            route_account = await session.scalar(select(Route.account_id).where(Route.id == row.route_id))
            if route_account != account_id:
                raise HTTPException(status_code=403, detail="投递不属于当前账号")
        source_titles, destinations, route_account_map = await _channel_maps(session, account_id)
        return _serialise_delivery(row, source_titles, destinations, route_account_map)


@router.post("/deliveries/{delivery_id}/retry", response_model=DeliveryActionOut)
async def retry_delivery(delivery_id: int, db: Database = Depends(get_db), _user=Depends(current_user)):
    """Put one row back in the queue, whatever its status (except sending).

    Batch retry only touches `failed`; a `skipped` row is often a decision the operator
    wants to revisit after fixing the cause (a permission, a filter threshold).
    """
    async with db.write() as session:
        row = await session.get(Delivery, delivery_id)
        if row is None:
            raise HTTPException(status_code=404, detail="投递不存在")
        if row.status == D_SENT:
            raise HTTPException(status_code=409, detail="这条已经发出去了")
        if row.status == D_SENDING:
            raise HTTPException(status_code=409, detail="这条正在发送，等它结束再说")
        row.status = D_PENDING
        row.attempts = 0
        row.next_attempt_at = now()
        row.error = None
        return {"id": row.id, "status": row.status}


@router.post("/deliveries/{delivery_id}/skip", response_model=DeliveryActionOut)
async def skip_delivery(delivery_id: int, db: Database = Depends(get_db), _user=Depends(current_user)):
    """Give up on one row without waiting for its retry budget to run out."""
    async with db.write() as session:
        row = await session.get(Delivery, delivery_id)
        if row is None:
            raise HTTPException(status_code=404, detail="投递不存在")
        if row.status in (D_SENT, D_SKIPPED):
            raise HTTPException(status_code=409, detail="这条已经没有可跳过的内容")
        if row.status == D_SENDING:
            raise HTTPException(status_code=409, detail="这条正在发送，等它结束再说")
        row.status = D_SKIPPED
        row.error = "SKIPPED: 手动跳过"
        return {"id": row.id, "status": row.status}

@router.get("/deliveries.csv")
async def export_deliveries(
    status_filter: str | None = None,
    route_id: int | None = None,
    destination_id: int | None = None,
    origin: str | None = None,
    q: str | None = None,
    account_id: int | None = None,
    reason: str | None = None,
    source_id: int | None = None,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """The same list the UI shows, as a spreadsheet the operator can keep.

    Written with a BOM so Excel opens the Chinese headers instead of mojibake.
    """
    async with db.read() as session:
        if source_id is not None:
            source = await session.get(Source, source_id)
            if source is None or (account_id is not None and source.account_id != account_id):
                raise HTTPException(status_code=404, detail="source not found")
            if account_id is None:
                account_id = source.account_id
        query = await _filtered_deliveries(
            session,
            status_filter=status_filter,
            route_id=route_id,
            destination_id=destination_id,
            origin=origin,
            q=q,
            before_id=None,
            account_id=account_id,
            reason=reason,
            source_id=source_id,
        )
        if query is None:
            rows: list[Delivery] = []
        else:
            rows = (await session.scalars(query.limit(CSV_LIMIT))).all()
        source_titles, destinations, route_account = await _channel_maps(session, account_id)

    buffer = io.StringIO()
    writer = csv.writer(buffer)
    writer.writerow(["时间", "来源频道", "目标频道", "状态", "方式", "触发", "尝试次数", "耗时(秒)", "错误"])
    for row in rows:
        owner = route_account.get(row.route_id)
        destination = _lookup(destinations, owner, row.dst_channel_id)
        latency = ""
        if row.sent_at and row.received_at:
            latency = round((row.sent_at - row.received_at).total_seconds(), 1)
        writer.writerow(
            [
                (row.sent_at or row.received_at or row.created_at).strftime("%Y-%m-%d %H:%M:%S"),
                _lookup(source_titles, owner, row.src_channel_id) or "未知来源",
                destination.title if destination else "未知目标",
                STATUS_LABELS.get(row.status, row.status),
                STRATEGY_LABELS.get(row.strategy, row.strategy or ""),
                ORIGIN_LABELS.get(row.origin, row.origin or ""),
                row.attempts,
                latency,
                (row.error or "").replace("\n", " "),
            ]
        )
    stamp = now().strftime("%Y%m%d-%H%M%S")
    return Response(
        "\ufeff" + buffer.getvalue(),
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="tg-copy-deliveries-{stamp}.csv"'},
    )


class RetryRequest(BaseModel):
    route_id: int | None = None
    ids: list[int] | None = None
    destination_id: int | None = None
    account_id: int | None = None


@router.post("/deliveries/retry", response_model=RetryOut)
async def retry_failed(payload: RetryRequest, db: Database = Depends(get_db), _user=Depends(current_user)):
    """Requeue failed deliveries: everything (optionally one route), or picked ids."""
    async with db.write() as session:
        query = select(Delivery).where(Delivery.status == D_FAILED)
        if payload.account_id is not None:
            query = query.where(
                Delivery.route_id.in_(select(Route.id).where(Route.account_id == payload.account_id))
            )
        if payload.ids:
            query = query.where(Delivery.id.in_(payload.ids))
        if payload.route_id is not None:
            query = query.where(Delivery.route_id == payload.route_id)
        if payload.destination_id is not None:
            destination = await session.get(Destination, payload.destination_id)
            if destination is None:
                return {"retried": 0}
            if payload.account_id is not None and destination.account_id != payload.account_id:
                return {"retried": 0}
            query = query.where(Delivery.dst_channel_id == destination.channel_id)
        rows = (await session.scalars(query)).all()
        for row in rows:
            row.status = D_PENDING
            row.attempts = 0
            row.next_attempt_at = now()
            row.error = None
        return {"retried": len(rows)}


@router.get("/logs", response_model=list[LogRecordOut])
async def list_logs(
    limit: int = 100,
    level: str | None = None,
    _user=Depends(current_user),
):
    """Recent application log lines, newest first.

    Served from the in-process ring buffer (see app/obs/logbuffer.py): the old
    `logs` table was never written to, so this endpoint always returned [].
    """
    limit = max(1, min(limit, 500))
    return logbuffer.records(limit=limit, level=level)


@router.get("/deliveries/{delivery_id}/thumb")
async def delivery_thumb(
    delivery_id: int,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """The first frame / largest static thumbnail of a delivered message.

    Fetched once per (account, channel, message) and cached on disk: the delivery
    drawer can be opened as often as the operator likes without touching Telegram.
    """
    async with db.read() as session:
        row = await session.get(Delivery, delivery_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "delivery not found")
        route = await session.get(Route, row.route_id)
        if route is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "delivery not found")
        account_id = route.account_id
        channel_id = row.src_channel_id
        msg_id = row.src_msg_id
    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    try:
        data = await thumbs.fetch(runtime, channel_id, msg_id)
    except thumbs.ThumbUnavailable as exc:
        raise HTTPException(status.HTTP_404_NOT_FOUND, str(exc)) from exc
    except errors.FloodError as exc:
        raise HTTPException(status.HTTP_429_TOO_MANY_REQUESTS, f"Telegram asked to wait {exc.seconds}s") from exc
    return Response(
        data,
        media_type="image/jpeg",
        headers={"Cache-Control": "private, max-age=604800"},
    )

