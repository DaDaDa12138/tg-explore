"""Read-only source management API: bounded list, locate/detail, effective rules.

The legacy GET /api/sources and GET /api/folders responses stay unchanged.
This module adds the paged, SQL-filtered view the Sources page needs so a
normal account can browse every source (not only the exception subset) and a
deep link can resolve a source by id without scanning folders client-side.
"""
from __future__ import annotations

from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from sqlalchemy import and_, case, exists, func, literal, or_, select
from sqlalchemy.orm import selectinload

from app.api.deps import current_user, get_db
from app.api.schemas import (
    SourceDeliveryCountsOut,
    SourceDetailOut,
    SourceListPageOut,
    SourceListSummaryOut,
)
from app.db.models import (
    D_FAILED,
    D_PENDING,
    D_SENDING,
    D_SENT,
    D_SKIPPED,
    Account,
    Delivery,
    Folder,
    FolderSource,
    Route,
    Source,
)
from app.db.session import Database
from app.pipeline.source_rules import classify_configured_routes, resolve_effective_routes
from app.telegram.health import source_issue
from app.utils import now, utc_iso

router = APIRouter(prefix="/api/accounts", tags=["sources"])

SOURCE_LIST_SCHEMA = "tgcopy-source-list-1"
SOURCE_DETAIL_SCHEMA = "tgcopy-source-detail-1"

View = Literal["all", "unassigned", "folder"]
StatusFilter = Literal["all", "enabled", "off", "unreadable", "read_error", "not_joined"]
SortKey = Literal["title", "id", "updated", "synced", "lag"]


def _escape_like(value: str) -> str:
    """Make user text literal inside an ILIKE pattern (ESCAPE '\\')."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _has_source_error():
    return and_(Source.last_error.is_not(None), func.trim(Source.last_error) != "")


def _assigned_to_account(account_id: int):
    """EXISTS: this source is in at least one folder owned by the account."""
    return exists(
        select(literal(1))
        .select_from(FolderSource)
        .join(Folder, Folder.id == FolderSource.folder_id)
        .where(FolderSource.source_id == Source.id, Folder.account_id == account_id)
    )


def _source_read_state(source: Source) -> str:
    """Cursor-level read state; last_error is a separate axis."""
    if not source.enabled:
        return "disabled"
    if source.unreadable:
        return "unreadable"
    if source.last_synced_at is None:
        return "unknown"
    if int(source.head_msg_id or 0) > int(source.last_msg_id or 0):
        return "behind"
    return "caught_up"


def _rule_payload(route: Route) -> dict:
    destination = route.destination
    return {
        "id": route.id,
        "mode": route.mode,
        "scope": "source" if route.source_id is not None else "folder",
        "folder_title": route.folder.title if route.folder is not None else None,
        "destination_id": route.destination_id,
        "destination_channel_id": int(destination.channel_id) if destination is not None else 0,
        "destination_title": destination.title if destination is not None else "",
        "destination_username": destination.username if destination is not None else None,
    }


def _account_folders(source: Source, account_id: int) -> list[Folder]:
    return sorted(
        (folder for folder in source.folders if folder.account_id == account_id),
        key=lambda folder: folder.id,
    )


def _row_payload(source: Source, *, account_id: int, routes: list[Route]) -> dict:
    folders = _account_folders(source, account_id)
    folder_ids = {folder.id for folder in folders}
    effective = resolve_effective_routes(routes, source_id=source.id, folder_ids=folder_ids)
    error_code: str | None = None
    error_label: str | None = None
    if source.last_error:
        error_code, error_label = source_issue(source.last_error)
    block_code: str | None = None
    block_label: str | None = None
    if source.block_reason:
        block_code, block_label = source_issue(source.block_reason)
        if block_code == "catchup_failed":
            block_code, block_label = "restricted", "频道受限（原因未分类）"
    return {
        "id": source.id,
        "channel_id": source.channel_id,
        "title": source.title,
        "username": source.username,
        "kind": source.kind,
        "is_member": bool(source.is_member),
        "can_read": bool(source.can_read),
        "noforwards": bool(source.noforwards),
        "restricted": bool(source.restricted),
        "unreadable": bool(source.unreadable),
        "enabled": bool(source.enabled),
        "error_code": error_code,
        "error_label": error_label,
        "block_code": block_code,
        "block_label": block_label,
        "last_msg_id": int(source.last_msg_id or 0),
        "head_msg_id": int(source.head_msg_id or 0),
        "lag": max(0, int(source.head_msg_id or 0) - int(source.last_msg_id or 0)),
        "read_state": _source_read_state(source),
        "record_updated_at": utc_iso(source.updated_at),
        "last_synced_at": utc_iso(source.last_synced_at),
        "folders": [{"id": item.id, "folder_id": item.folder_id, "title": item.title} for item in folders],
        "rule_count": len(effective),
        "rules": [_rule_payload(route) for route in effective],
        "rules_truncated": False,
    }


async def _account_routes(session, account_id: int) -> list[Route]:
    return list(
        (
            await session.scalars(
                select(Route).where(Route.account_id == account_id).order_by(Route.id)
            )
        )
        .unique()
        .all()
    )


async def _account_or_404(session, account_id: int) -> Account:
    account = await session.get(Account, account_id)
    if account is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "account not found")
    return account


@router.get("/{account_id}/sources", response_model=SourceListPageOut)
async def list_account_sources(
    account_id: int,
    view: View = "all",
    folder: int | None = None,
    q: str = Query("", max_length=100),
    status_filter: StatusFilter = Query("all", alias="status"),
    sort: SortKey = "title",
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """One bounded page of an account's sources: all, unassigned or one folder.

    Counts in the summary are account-wide; q/status only narrow the page and
    its total. Nothing here reads Telegram or writes any row.
    """
    term = q.strip()
    if view == "folder" and folder is None:
        raise HTTPException(status.HTTP_422_UNPROCESSABLE_ENTITY, "folder is required for view=folder")
    if folder is not None and view == "all":
        view = "folder"
    if view != "folder":
        folder = None

    async with db.read() as session:
        await _account_or_404(session, account_id)
        if folder is not None:
            folder_row = await session.get(Folder, folder)
            if folder_row is None or folder_row.account_id != account_id:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "folder not found")

        folders = list(
            (
                await session.scalars(
                    select(Folder).where(Folder.account_id == account_id).order_by(Folder.folder_id, Folder.id)
                )
            ).all()
        )

        assigned = _assigned_to_account(account_id)
        summary_row = (
            await session.execute(
                select(
                    func.count(Source.id),
                    func.coalesce(func.sum(case((~assigned, 1), else_=0)), 0),
                    func.coalesce(func.sum(case((Source.enabled.is_(True), 1), else_=0)), 0),
                    func.coalesce(func.sum(case((Source.enabled.is_(False), 1), else_=0)), 0),
                    func.coalesce(
                        func.sum(case((and_(Source.enabled.is_(True), Source.unreadable.is_(True)), 1), else_=0)), 0
                    ),
                    func.coalesce(
                        func.sum(
                            case(
                                (
                                    and_(
                                        Source.enabled.is_(True),
                                        Source.unreadable.is_(False),
                                        _has_source_error(),
                                    ),
                                    1,
                                ),
                                else_=0,
                            )
                        ),
                        0,
                    ),
                    func.coalesce(func.sum(case((Source.is_member.is_(False), 1), else_=0)), 0),
                ).where(Source.account_id == account_id)
            )
        ).one()
        summary = SourceListSummaryOut(
            sources_total=int(summary_row[0] or 0),
            unassigned=int(summary_row[1] or 0),
            enabled=int(summary_row[2] or 0),
            disabled=int(summary_row[3] or 0),
            unreadable=int(summary_row[4] or 0),
            read_error=int(summary_row[5] or 0),
            not_joined=int(summary_row[6] or 0),
            folders=len(folders),
        )

        filters = [Source.account_id == account_id]
        if view == "unassigned":
            filters.append(~assigned)
        elif view == "folder" and folder is not None:
            filters.append(
                Source.id.in_(select(FolderSource.source_id).where(FolderSource.folder_id == folder))
            )
        if status_filter == "enabled":
            filters.append(Source.enabled.is_(True))
        elif status_filter == "off":
            filters.append(Source.enabled.is_(False))
        elif status_filter == "unreadable":
            filters.append(and_(Source.enabled.is_(True), Source.unreadable.is_(True)))
        elif status_filter == "read_error":
            filters.append(
                and_(Source.enabled.is_(True), Source.unreadable.is_(False), _has_source_error())
            )
        elif status_filter == "not_joined":
            filters.append(Source.is_member.is_(False))
        if term:
            pattern = f"%{_escape_like(term)}%"
            search = or_(
                Source.title.ilike(pattern, escape="\\"),
                Source.username.ilike(pattern, escape="\\"),
            )
            # A numeric query can also be the local Source.id (not a Telegram id).
            if term.isdigit() and len(term) <= 18:
                search = or_(search, Source.id == int(term))
            filters.append(search)

        order = {
            "title": (Source.title.asc(), Source.id.asc()),
            "id": (Source.id.asc(),),
            "updated": (Source.updated_at.desc(), Source.id.asc()),
            "synced": (Source.last_synced_at.desc(), Source.id.asc()),
            "lag": ((Source.head_msg_id - Source.last_msg_id).desc(), Source.id.asc()),
        }[sort]

        total = int((await session.scalar(select(func.count(Source.id)).where(*filters))) or 0)
        sources = list(
            (
                await session.scalars(
                    select(Source)
                    .where(*filters)
                    .options(selectinload(Source.folders))
                    .order_by(*order)
                    .limit(limit)
                    .offset(offset)
                )
            ).all()
        )
        routes = await _account_routes(session, account_id)
        items = [_row_payload(source, account_id=account_id, routes=routes) for source in sources]

        return {
            "schema_version": SOURCE_LIST_SCHEMA,
            "generated_at": utc_iso(now()),
            "account_id": account_id,
            "view": view,
            "folder": folder,
            "q": term,
            "status": status_filter,
            "sort": sort,
            "limit": limit,
            "offset": offset,
            "total": total,
            "has_more": offset + len(items) < total,
            "summary": summary,
            "folders": [
                {
                    "id": item.id,
                    "folder_id": item.folder_id,
                    "title": item.title,
                    "emoticon": item.emoticon,
                }
                for item in folders
            ],
            "items": items,
        }


@router.get("/{account_id}/sources/{source_id}", response_model=SourceDetailOut)
async def get_account_source(
    account_id: int,
    source_id: int,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """O(1) account-scoped source detail: the locate target for deep links."""
    async with db.read() as session:
        await _account_or_404(session, account_id)
        source = await session.scalar(
            select(Source).where(Source.id == source_id).options(selectinload(Source.folders))
        )
        if source is None or source.account_id != account_id:
            # A source from another account is indistinguishable from a missing one.
            raise HTTPException(status.HTTP_404_NOT_FOUND, "source not found")

        routes = await _account_routes(session, account_id)
        folders = _account_folders(source, account_id)
        folder_ids = {item.id for item in folders}
        effective = resolve_effective_routes(routes, source_id=source.id, folder_ids=folder_ids)
        classified = classify_configured_routes(
            routes, source_id=source.id, folder_ids=folder_ids, effective=effective
        )
        configured_rules = []
        for entry in classified:
            route = entry["route"]
            destination = route.destination
            configured_rules.append(
                {
                    "id": route.id,
                    "mode": route.mode,
                    "enabled": bool(route.enabled),
                    "scope": "source" if route.source_id is not None else "folder",
                    "folder_id": route.folder_id,
                    "folder_title": route.folder.title if route.folder is not None else None,
                    "destination_id": route.destination_id,
                    "destination_channel_id": int(destination.channel_id) if destination is not None else 0,
                    "destination_title": destination.title if destination is not None else "",
                    "destination_username": destination.username if destination is not None else None,
                    "status": entry["status"],
                    "reason": entry["reason"],
                    "winner_rule_id": entry["winner_rule_id"],
                }
            )

        counts = {"total": 0, "sent": 0, "failed": 0, "pending": 0, "skipped": 0}
        status_rows = (
            await session.execute(
                select(Delivery.status, func.count(Delivery.id))
                .where(
                    Delivery.source_id == source.id,
                    Delivery.route_id.in_(select(Route.id).where(Route.account_id == account_id)),
                )
                .group_by(Delivery.status)
            )
        ).all()
        for value, count in status_rows:
            count = int(count or 0)
            counts["total"] += count
            if value == D_SENT:
                counts["sent"] += count
            elif value == D_FAILED:
                counts["failed"] += count
            elif value in (D_PENDING, D_SENDING):
                counts["pending"] += count
            elif value == D_SKIPPED:
                counts["skipped"] += count

        return {
            "schema_version": SOURCE_DETAIL_SCHEMA,
            "generated_at": utc_iso(now()),
            "account_id": account_id,
            "item": _row_payload(source, account_id=account_id, routes=routes),
            "configured_rules": configured_rules,
            "effective_rule_count": len(effective),
            "overridden_rule_count": sum(1 for item in configured_rules if item["status"] == "overridden"),
            "disabled_rule_count": sum(1 for item in configured_rules if item["status"] == "disabled"),
            "delivery_counts": SourceDeliveryCountsOut(**counts).model_dump(),
        }
