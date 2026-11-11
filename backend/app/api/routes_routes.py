"""Route (mapping) management plus manual controls."""
from __future__ import annotations

from datetime import timedelta, timezone
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import delete, func, or_, select, update

from app.api.deps import current_user, get_app_config, get_db, get_runtimes
from app.api.routes_stats import _channel_maps, _serialise_delivery
from app.api.schemas import (
    BackfillStartOut,
    OkOut,
    RouteDetailOut,
    RouteOut,
    RoutePreviewOut,
    RoutePurgeOut,
)
from app.config import Settings
from app.db.models import (
    D_FAILED,
    D_PENDING,
    D_SENDING,
    D_SENT,
    D_SKIPPED,
    MODE_COPY,
    MODE_FORWARD,
    MODE_REUPLOAD,
    Delivery,
    Destination,
    Folder,
    FolderSource,
    Route,
    Source,
    TrafficBucket,
)
from app.db.session import Database
from app.pipeline.preview import preview_route
from app.pipeline.transform import DEFAULT_TZ, validate_filter
from app.telegram.runtime import RuntimeManager
from app.traffic_store import cycle_window, load_traffic, zone
from app.utils import now, utc_iso

router = APIRouter(prefix="/api/routes", tags=["routes"])

MODES = {MODE_FORWARD, MODE_COPY, MODE_REUPLOAD}


class RouteCreate(BaseModel):
    account_id: int
    destination_id: int
    folder_id: int | None = None
    source_id: int | None = None
    mode: str = MODE_FORWARD
    enabled: bool = True
    auto_reupload: bool = True
    attribution: bool = True
    dedupe: bool = True
    include_comments: bool = False
    filter_json: dict[str, Any] | None = None
    transform_json: dict[str, Any] | None = None


class RouteUpdate(BaseModel):
    """Every field is optional; only the ones present in the request are applied."""

    destination_id: int | None = None
    folder_id: int | None = None
    source_id: int | None = None
    mode: str | None = None
    enabled: bool | None = None
    auto_reupload: bool | None = None
    attribution: bool | None = None
    dedupe: bool | None = None
    include_comments: bool | None = None
    filter_json: dict[str, Any] | None = None
    transform_json: dict[str, Any] | None = None


async def _folder_pk(session, account_id: int, folder_id: int) -> int:
    """Translate a Telegram folder id (2, 3, …) into the local primary key."""
    folder = await session.scalar(
        select(Folder).where(Folder.account_id == account_id, Folder.folder_id == folder_id)
    )
    if folder is None:
        # Tolerate clients that send the primary key instead of the Telegram folder id.
        folder = await session.get(Folder, folder_id)
        if folder is None or folder.account_id != account_id:
            raise HTTPException(
                status.HTTP_404_NOT_FOUND,
                f"folder not found (folder_id={folder_id}, account_id={account_id}); "
                "sync folders first, then retry",
            )
    return folder.id


async def _reject_duplicate(
    session,
    account_id: int,
    destination_id: int,
    folder_pk: int | None,
    source_id: int | None,
    exclude_id: int | None = None,
) -> None:
    query = select(Route).where(
        Route.account_id == account_id,
        Route.destination_id == destination_id,
        Route.folder_id == folder_pk,
        Route.source_id == source_id,
    )
    if exclude_id is not None:
        query = query.where(Route.id != exclude_id)
    existing = await session.scalar(query)
    if existing is not None:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"该来源到该目标的规则已存在（#{existing.id}），请直接在规则列表里编辑它",
        )


async def _scope_channels(
    session, account_id: int, folder_pk: int | None, source_id: int | None
) -> set[int]:
    """The source channels a rule reads, as Telegram channel ids."""
    if source_id is not None:
        source = await session.get(Source, source_id)
        return {int(source.channel_id)} if source is not None and source.account_id == account_id else set()
    if folder_pk is None:
        return set()
    ids = (
        await session.scalars(
            select(FolderSource.source_id).where(FolderSource.folder_id == folder_pk)
        )
    ).all()
    if not ids:
        return set()
    return {
        int(value)
        for value in (
            await session.scalars(
                select(Source.channel_id).where(
                    Source.account_id == account_id, Source.id.in_(list(ids))
                )
            )
        ).all()
    }


async def _reject_overlap(
    session,
    account_id: int,
    destination_id: int,
    folder_pk: int | None,
    source_id: int | None,
    *,
    exclude_id: int | None = None,
) -> None:
    """Refuse two enabled rules that read the same channel into one destination.

    The queue de-duplicates by destination, so the second rule would silently win or
    lose depending on row order. Two folders can overlap; that is a configuration
    error, not a feature, and it must be reported instead of half-delivered.
    """
    channels = await _scope_channels(session, account_id, folder_pk, source_id)
    if not channels:
        return
    query = select(Route).where(
        Route.account_id == account_id,
        Route.destination_id == destination_id,
        Route.enabled.is_(True),
    )
    if exclude_id is not None:
        query = query.where(Route.id != exclude_id)
    for other in (await session.scalars(query)).all():
        shared = channels & await _scope_channels(session, account_id, other.folder_id, other.source_id)
        if shared:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"来源频道与规则 #{other.id} 重复（同一目标频道），请合并规则或改用单频道来源",
            )


async def _reject_echo(
    session,
    account_id: int,
    destination_id: int,
    folder_pk: int | None,
    source_id: int | None,
) -> None:
    """Refuse a rule whose destination is one of the channels it reads.

    A folder rule covers every channel of the folder, and a destination may well sit
    in it: Rack-2 is both a target and a member of a folder that another rule reads.
    The copy lands in the destination, the destination is read as a source, the copy
    is forwarded again -- one rule quietly becomes an endless loop of its own output.
    A single-source rule pointing at its own destination is the same loop, shorter.
    """
    destination = await session.get(Destination, destination_id)
    if destination is None or destination.account_id != account_id:
        return
    channel_id = int(destination.channel_id)
    if source_id is not None:
        source = await session.get(Source, source_id)
        if source is not None and int(source.channel_id) == channel_id:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "来源就是这个目标频道本身：规则会把自己发出的消息再转一遍，请换一个来源",
            )
        return
    if folder_pk is None:
        return
    clash = await session.scalar(
        select(Source.id)
        .join(FolderSource, FolderSource.source_id == Source.id)
        .where(
            FolderSource.folder_id == folder_pk,
            Source.account_id == account_id,
            Source.channel_id == channel_id,
        )
    )
    if clash is not None:
        detail = (
            f"目标频道「{destination.title}」在这个分组里（来源 #{clash}）：整组转发会把"
            "自己发出的消息再转一遍，请换一个目标，或把规则改成单频道来源"
        )
        raise HTTPException(status.HTTP_400_BAD_REQUEST, detail)


def _serialise(route: Route, stats: dict | None = None) -> dict:
    return {
        "id": route.id,
        "account_id": route.account_id,
        "folder": (
            {"id": route.folder.id, "folder_id": route.folder.folder_id, "title": route.folder.title}
            if route.folder
            else None
        ),
        "source": {"id": route.source.id, "title": route.source.title} if route.source else None,
        "destination": {
            "id": route.destination.id,
            "channel_id": route.destination.channel_id,
            "title": route.destination.title,
            "username": route.destination.username,
            "slowmode_seconds": route.destination.slowmode_seconds,
        },
        "mode": route.mode,
        "enabled": route.enabled,
        "auto_reupload": route.auto_reupload,
        "attribution": route.attribution,
        "dedupe": route.dedupe,
        "include_comments": route.include_comments,
        "stats": stats
        or {"sent_24h": 0, "failed_24h": 0, "pending": 0, "last_sent_at": None},
        "filter_json": route.filter_json,
        "transform_json": route.transform_json,
        "paused_reason": route.paused_reason,
        "last_delivery_at": utc_iso(route.last_delivery_at),
    }


@router.get("", response_model=list[RouteOut])
async def list_routes(
    account_id: int,
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    async with db.read() as session:
        rows = (
            await session.scalars(select(Route).where(Route.account_id == account_id).order_by(Route.id))
        ).unique().all()
        if not rows:
            return []
        ids = [row.id for row in rows]
        since = now() - timedelta(hours=24)
        recent = (
            await session.execute(
                select(Delivery.route_id, Delivery.status, func.count(), func.max(Delivery.sent_at))
                .where(
                    Delivery.route_id.in_(ids),
                    or_(Delivery.sent_at >= since, Delivery.updated_at >= since),
                )
                .group_by(Delivery.route_id, Delivery.status)
            )
        ).all()
        queued = dict(
            (
                await session.execute(
                    select(Delivery.route_id, func.count())
                    .where(
                        Delivery.route_id.in_(ids),
                        Delivery.status.in_((D_PENDING, D_SENDING)),
                    )
                    .group_by(Delivery.route_id)
                )
            ).all()
        )
        # Traffic of the current billing cycle, so the rule card can show what the
        # rule has cost so far without opening the traffic page.
        record = await load_traffic(db)
        cycle_start, _cycle_end = cycle_window(
            int(record["reset_day"]), now(), zone(settings.traffic_timezone)
        )
        moved: dict[int, tuple[int, int]] = {}
        for route_id, down, up in (
            await session.execute(
                select(
                    TrafficBucket.route_id,
                    func.coalesce(func.sum(TrafficBucket.down_bytes), 0),
                    func.coalesce(func.sum(TrafficBucket.up_bytes), 0),
                )
                .where(TrafficBucket.route_id.in_(ids), TrafficBucket.bucket >= cycle_start)
                .group_by(TrafficBucket.route_id)
            )
        ).all():
            moved[int(route_id)] = (int(down or 0), int(up or 0))
        stats: dict[int, dict] = {
            route_id: {
                "sent_24h": 0,
                "failed_24h": 0,
                "pending": queued.get(route_id, 0),
                "last_sent_at": None,
                "traffic": {
                    "down": int(moved.get(route_id, (0, 0))[0]),
                    "up": int(moved.get(route_id, (0, 0))[1]),
                    "total": int(moved.get(route_id, (0, 0))[0]) + int(moved.get(route_id, (0, 0))[1]),
                },
            }
            for route_id in ids
        }
        for route_id, status_value, count, last_sent in recent:
            entry = stats[route_id]
            if status_value == D_SENT:
                entry["sent_24h"] += count
                if last_sent is not None:
                    entry["last_sent_at"] = utc_iso(last_sent)
            elif status_value == D_FAILED:
                entry["failed_24h"] += count
        return [_serialise(row, stats[row.id]) for row in rows]


@router.post("", response_model=RouteOut)
async def create_route(
    payload: RouteCreate,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    if payload.mode not in MODES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"mode must be one of {sorted(MODES)}")
    if (payload.folder_id is None) == (payload.source_id is None):
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "exactly one of folder_id or source_id is required")
    problems = validate_filter(payload.filter_json)
    if problems:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "；".join(problems))
    async with db.write() as session:
        destination = await session.get(Destination, payload.destination_id)
        if destination is None or destination.account_id != payload.account_id:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "destination not found")
        folder_pk: int | None = None
        if payload.folder_id is not None:
            folder_pk = await _folder_pk(session, payload.account_id, payload.folder_id)
        if payload.source_id is not None:
            source = await session.get(Source, payload.source_id)
            if source is None or source.account_id != payload.account_id:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "source not found")
        await _reject_duplicate(
            session,
            payload.account_id,
            payload.destination_id,
            folder_pk,
            payload.source_id,
        )
        await _reject_echo(
            session,
            payload.account_id,
            payload.destination_id,
            folder_pk,
            payload.source_id,
        )
        if payload.enabled:
            await _reject_overlap(
                session,
                payload.account_id,
                payload.destination_id,
                folder_pk,
                payload.source_id,
            )
        route = Route(
            account_id=payload.account_id,
            destination_id=payload.destination_id,
            folder_id=folder_pk,
            source_id=payload.source_id,
            mode=payload.mode,
            enabled=payload.enabled,
            auto_reupload=payload.auto_reupload,
            attribution=payload.attribution,
            dedupe=payload.dedupe,
            include_comments=payload.include_comments,
            filter_json=payload.filter_json,
            transform_json=payload.transform_json,
        )
        session.add(route)
        await session.flush()
        route_id = route.id
        enabled = route.enabled
    runtime = runtimes.get(payload.account_id)
    if runtime is not None:
        if destination is not None and enabled:
            runtime.ensure_worker(route_id, destination.channel_id)
        # Which channels are polled every round depends on what enabled rules read.
        await runtime.reload_sources()
    async with db.read() as session:
        route = await session.get(Route, route_id)
        return _serialise(route)


@router.patch("/{route_id}", response_model=RouteOut)
async def update_route(
    route_id: int,
    payload: RouteUpdate,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    fields = payload.model_fields_set
    async with db.write() as session:
        route = await session.get(Route, route_id)
        if route is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "route not found")
        was_enabled = bool(route.enabled)
        if payload.mode is not None:
            if payload.mode not in MODES:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "invalid mode")
            route.mode = payload.mode
        if payload.enabled is not None:
            route.enabled = payload.enabled
            if payload.enabled:
                route.paused_reason = None
        if payload.auto_reupload is not None:
            route.auto_reupload = payload.auto_reupload
        if payload.attribution is not None:
            route.attribution = payload.attribution
        if payload.dedupe is not None:
            route.dedupe = payload.dedupe
        if payload.include_comments is not None:
            route.include_comments = payload.include_comments
        if "filter_json" in fields:
            problems = validate_filter(payload.filter_json)
            if problems:
                raise HTTPException(status.HTTP_400_BAD_REQUEST, "；".join(problems))
            route.filter_json = payload.filter_json or None
        if "transform_json" in fields:
            route.transform_json = payload.transform_json or None
        scope_changed = bool({"folder_id", "source_id"} & fields)
        rescoped = bool({"destination_id", "folder_id", "source_id"} & fields)
        previous_destination_id = route.destination_id
        moved_to: int | None = None
        if rescoped:
            destination_id = route.destination_id
            if "destination_id" in fields:
                if payload.destination_id is None:
                    raise HTTPException(status.HTTP_400_BAD_REQUEST, "destination_id cannot be null")
                destination = await session.get(Destination, payload.destination_id)
                if destination is None or destination.account_id != route.account_id:
                    raise HTTPException(status.HTTP_404_NOT_FOUND, "destination not found")
                destination_id = destination.id
                if destination_id != previous_destination_id:
                    moved_to = destination.channel_id
            folder_pk = route.folder_id
            source_id = route.source_id
            if {"folder_id", "source_id"} & fields:
                if (payload.folder_id is None) == (payload.source_id is None):
                    raise HTTPException(
                        status.HTTP_400_BAD_REQUEST, "exactly one of folder_id or source_id is required"
                    )
                if payload.folder_id is not None:
                    folder_pk = await _folder_pk(session, route.account_id, payload.folder_id)
                    source_id = None
                else:
                    source = await session.get(Source, payload.source_id)
                    if source is None or source.account_id != route.account_id:
                        raise HTTPException(status.HTTP_404_NOT_FOUND, "source not found")
                    folder_pk = None
                    source_id = source.id
            await _reject_duplicate(
                session, route.account_id, destination_id, folder_pk, source_id, exclude_id=route.id
            )
            await _reject_echo(session, route.account_id, destination_id, folder_pk, source_id)
            route.destination_id = destination_id
            route.folder_id = folder_pk
            route.source_id = source_id
            if moved_to is not None:
                # The queued rows were selected for the old destination. Sending them
                # to the new one would publish a backlog nobody asked for; leaving them
                # pending would drain for ever under a rule that no longer matches.
                await session.execute(
                    update(Delivery)
                    .where(Delivery.route_id == route.id, Delivery.status == D_PENDING)
                    .values(
                        status=D_SKIPPED,
                        error="SCOPE: 目标频道已变更，排队中的消息未发送",
                    )
                )
            elif scope_changed:
                # Same destination, narrower source: rows from a channel that left the
                # folder are no longer this rule's business.
                channels = await _scope_channels(
                    session, route.account_id, route.folder_id, route.source_id
                )
                stmt = update(Delivery).where(
                    Delivery.route_id == route.id, Delivery.status == D_PENDING
                )
                if channels:
                    stmt = stmt.where(Delivery.src_channel_id.notin_(channels))
                await session.execute(
                    stmt.values(
                        status=D_SKIPPED,
                        error="SCOPE: 规则来源已变更，排队中的消息未发送",
                    )
                )
        if route.enabled and (rescoped or (payload.enabled and not was_enabled)):
            await _reject_overlap(
                session,
                route.account_id,
                route.destination_id,
                route.folder_id,
                route.source_id,
                exclude_id=route.id,
            )
        account_id = route.account_id
        await session.flush()
        destination_channel = route.destination.channel_id
        enabled = route.enabled
        result = _serialise(route)
    runtime = runtimes.get(account_id)
    if runtime is not None:
        if enabled:
            runtime.ensure_worker(route_id, destination_channel)
        else:
            # A rule switched off must stop draining its queue: the parked rows stay
            # pending and resume exactly where they were once it is switched back on.
            await runtime.drop_worker(route_id)
        await runtime.reload_sources()
    return result


@router.delete("/{route_id}", response_model=OkOut)
async def delete_route(
    route_id: int,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    async with db.write() as session:
        route = await session.get(Route, route_id)
        if route is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "route not found")
        account_id = route.account_id
        await session.delete(route)
    runtime = runtimes.get(account_id)
    if runtime is not None:
        await runtime.drop_worker(route_id)
        await runtime.reload_sources()
    return {"ok": True}


@router.post("/{route_id}/queue/purge", response_model=RoutePurgeOut)
async def purge_route_queue(
    route_id: int,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Drop the frozen rows of a rule that is switched off.

    A disabled rule keeps its pending deliveries so it can resume where it stopped,
    which is right for a pause and wrong for a rule that will never run again: those
    rows sit in the table for ever and make every queue graph look stuck (24 rows
    from 2026-10-27 held tgcopy_queue_oldest_seconds at 54 hours).
    """
    async with db.write() as session:
        route = await session.get(Route, route_id)
        if route is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "route not found")
        if route.enabled:
            raise HTTPException(status.HTTP_409_CONFLICT, "disable the rule before clearing its queue")
        removed = await session.execute(
            delete(Delivery).where(
                Delivery.route_id == route_id, Delivery.status.in_((D_PENDING, D_SENDING))
            )
        )
    return {"ok": True, "removed": int(removed.rowcount or 0)}


@router.post("/{route_id}/backfill", response_model=BackfillStartOut)
async def backfill_route(
    route_id: int,
    limit: int = 200,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    async with db.read() as session:
        route = await session.get(Route, route_id)
        if route is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "route not found")
        account_id = route.account_id
    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    return await runtime.backfill(route_id, limit=limit)

def _route_series(rows, tz: ZoneInfo) -> list[dict[str, Any]]:
    """24 hourly buckets for one rule, ending with the current hour."""
    buckets: dict[str, dict[str, Any]] = {}
    end = now().replace(minute=0, second=0, microsecond=0)
    for offset in range(23, -1, -1):
        stamp = (end - timedelta(hours=offset)).replace(tzinfo=timezone.utc).astimezone(tz)
        label = stamp.strftime("%H:00")
        buckets[label] = {"hour": label, "sent": 0, "failed": 0}
    for status_value, sent_at, updated_at in rows:
        if status_value not in (D_SENT, D_FAILED):
            continue
        stamp = sent_at if status_value == D_SENT else updated_at
        if stamp is None:
            continue
        label = stamp.replace(tzinfo=timezone.utc).astimezone(tz).strftime("%H:00")
        if label in buckets:
            buckets[label]["sent" if status_value == D_SENT else "failed"] += 1
    return list(buckets.values())


@router.get("/{route_id}", response_model=RouteDetailOut)
async def get_route(
    route_id: int,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Everything one rule page needs, in one request.

    The list endpoint only carries a 24-hour counter per rule; the detail page asks
    a different question ("is this rule healthy?") and needs the channels it reads,
    the hourly shape, the strategies it falls back to and its recent failures.
    """
    since = now() - timedelta(hours=24)
    async with db.read() as session:
        route = await session.get(Route, route_id)
        if route is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "route not found")

        if route.source_id is not None:
            single = await session.get(Source, route.source_id)
            sources = [single] if single is not None else []
        elif route.folder_id is not None:
            sources = list(
                (
                    await session.scalars(
                        select(Source)
                        .join(FolderSource, FolderSource.source_id == Source.id)
                        .where(FolderSource.folder_id == route.folder_id)
                        .order_by(Source.title)
                    )
                ).all()
            )
        else:
            sources = []

        window = (
            await session.execute(
                select(Delivery.status, Delivery.sent_at, Delivery.updated_at).where(
                    Delivery.route_id == route_id,
                    or_(Delivery.sent_at >= since, Delivery.updated_at >= since),
                )
            )
        ).all()
        sent_24h = sum(1 for row in window if row[0] == D_SENT)
        failed_24h = sum(1 for row in window if row[0] == D_FAILED)
        pending = (
            await session.scalar(
                select(func.count(Delivery.id)).where(
                    Delivery.route_id == route_id, Delivery.status.in_((D_PENDING, D_SENDING))
                )
            )
        ) or 0
        last_sent_at = await session.scalar(
            select(func.max(Delivery.sent_at)).where(Delivery.route_id == route_id, Delivery.status == D_SENT)
        )
        strategies = dict(
            (
                await session.execute(
                    select(Delivery.strategy, func.count())
                    .where(
                        Delivery.route_id == route_id,
                        Delivery.status == D_SENT,
                        Delivery.sent_at >= since,
                    )
                    .group_by(Delivery.strategy)
                )
            ).all()
        )
        recent = list(
            (
                await session.scalars(
                    select(Delivery).where(Delivery.route_id == route_id).order_by(Delivery.id.desc()).limit(12)
                )
            ).all()
        )
        errors = list(
            (
                await session.scalars(
                    select(Delivery)
                    .where(Delivery.route_id == route_id, Delivery.status == D_FAILED)
                    .order_by(Delivery.updated_at.desc())
                    .limit(10)
                )
            ).all()
        )
        threads = {
            status_value: count
            for status_value, count in (
                await session.execute(
                    select(Delivery.status, func.count())
                    .where(
                        Delivery.route_id == route_id,
                        Delivery.thread_json.is_not(None),
                        Delivery.status.in_((D_PENDING, D_SENDING)),
                    )
                    .group_by(Delivery.status)
                )
            ).all()
        }
        source_titles, destinations, route_account = await _channel_maps(session, route.account_id)

    payload = _serialise(
        route,
        {
            "sent_24h": sent_24h,
            "failed_24h": failed_24h,
            "pending": pending,
            "last_sent_at": utc_iso(last_sent_at),
        },
    )
    return {
        "route": payload,
        "sources": [
            {
                "id": source.id,
                "channel_id": source.channel_id,
                "title": source.title,
                "username": source.username,
                "enabled": source.enabled,
                "unreadable": source.unreadable,
                "block_reason": source.block_reason,
                "lag": max(0, (source.head_msg_id or 0) - (source.last_msg_id or 0)),
                "last_synced_at": utc_iso(source.last_synced_at),
            }
            for source in sources
        ],
        "series": _route_series(window, ZoneInfo(DEFAULT_TZ)),
        "strategies": {
            "forward": strategies.get(MODE_FORWARD, 0),
            "copy": strategies.get(MODE_COPY, 0),
            "reupload": strategies.get(MODE_REUPLOAD, 0),
        },
        "recent": [
            _serialise_delivery(row, source_titles, destinations, route_account) for row in recent
        ],
        "errors": [
            {
                "id": row.id,
                "status": row.status,
                "error": row.error,
                "received_at": utc_iso(row.received_at),
            }
            for row in errors
        ],
        "threads": {"pending": threads.get(D_PENDING, 0), "sending": threads.get(D_SENDING, 0)},
    }


@router.get("/{route_id}/preview", response_model=RoutePreviewOut)
async def preview(
    route_id: int,
    limit: int = 30,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Dry-run: what would this rule do with the posts it last delivered?

    Reads the source messages again (a handful of history requests) and reports how
    each one would be classified now. Nothing is queued, nothing is sent.
    """
    limit = max(1, min(limit, 60))
    async with db.read() as session:
        route = await session.get(Route, route_id)
        if route is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "规则不存在")
        rows = list(
            (
                await session.scalars(
                    select(Delivery)
                    .where(Delivery.route_id == route_id, Delivery.status == D_SENT)
                    .order_by(Delivery.id.desc())
                    .limit(limit * 2)
                )
            ).all()
        )
        account_id = route.account_id
        # Whether a source refuses forwarding decides if this rule re-uploads its media
        # and therefore has a bill for the size cap to guard.
        noforwards = {
            int(channel_id): bool(flag)
            for channel_id, flag in (
                await session.execute(
                    select(Source.channel_id, Source.noforwards).where(Source.account_id == account_id)
                )
            ).all()
        }
    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "账号未连接，无法预演")
    result = await preview_route(runtime.client, route, rows, runtime.sources, limit, noforwards)
    return {"route_id": route_id, **result}

