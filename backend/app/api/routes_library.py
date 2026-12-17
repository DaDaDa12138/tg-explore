"""Media library API: browse host folders, define libraries, queue jobs.

A library binds one Telegram account and channel to one folder tree on the host.
The folder is never uploaded by the browser: the server reads it directly, which
is the only way a 40 GB remux can be imported without proxying it through the
admin's laptop.
"""
from __future__ import annotations

import asyncio
import hashlib
import secrets
from datetime import timedelta
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, delete, func, or_, select
from sqlalchemy.exc import IntegrityError
from telethon import errors
from telethon.tl import functions, types

from app.api.deps import current_user, get_app_config, get_db, get_runtimes
from app.config import Settings
from app.db.models import (
    LIB_FILE_DONE,
    LIB_FILE_FAILED,
    LIB_JOB_CANCELLED,
    LIB_JOB_DONE,
    LIB_JOB_FAILED,
    LIB_JOB_PAUSED,
    LIB_JOB_QUEUED,
    LIB_JOB_RUNNING,
    LIB_JOB_SCANNING,
    Account,
    AppSetting,
    Destination,
    Library,
    LibraryDir,
    LibraryFile,
    LibraryJob,
    LibraryPart,
    LibraryTraffic,
    LibraryWatchSource,
    Route,
)
from app.db.session import Database
from app.library import importer, scanner, uploader
from app.library.runtime import AccountMismatch, library_runtime
from app.library.webdav import GLOBAL_TOKEN_KEY, folder_name
from app.telegram.runtime import RuntimeManager
from app.utils import now, utc_iso

router = APIRouter(prefix="/api/library", tags=["library"])

VERIFY_MODES = {"size", "sample", "full"}
JOB_KINDS = {"upload", "reindex", "verify", "cleanup", "import"}
JobStatusFilter = Literal["queued", "scanning", "running", "paused", "cancelled", "done", "failed"]
JobKindFilter = Literal["upload", "reindex", "verify", "cleanup", "import"]
ACTIVE_JOB_STATUSES = {LIB_JOB_QUEUED, LIB_JOB_SCANNING, LIB_JOB_RUNNING, LIB_JOB_PAUSED}


class LibraryJobCleanup(BaseModel):
    total: int
    deleted: int
    waiting_verification: int
    waiting_cleanup: int
    unknown: int
    no_source: int
    retained: int
    policy_unknown: int
    failed: int
    state: str


class LibraryJobOrigin(BaseModel):
    kind: str
    torrent_hash_short: str | None = None
    torrent_name: str | None = None
    torrent_size: int | None = None
    added_on: int | None = None
    completed_at: int | None = None
    handoff_at: float | None = None
    count: int | None = None


class LibraryJobOut(BaseModel):
    id: int
    library_id: int
    kind: str
    root: str
    paths: list[str]
    status: str
    total: int
    done: int
    skipped: int
    failed: int
    bytes_total: int
    bytes_done: int
    error: str | None
    started_at: str | None
    finished_at: str | None
    next_run_at: str | None
    manifest_message_id: int | None
    manifest_state: str
    manifest_state_effective: str
    manifest_attempts: int
    source_id: int | None = None
    watch_source_id: int | None = None
    origin: LibraryJobOrigin | None = None
    cleanup: LibraryJobCleanup
    created_at: str | None


class LibraryJobsOut(BaseModel):
    items: list[LibraryJobOut]
    total: int
    limit: int
    offset: int


class LibraryArchiveSourceOut(BaseModel):
    id: int
    label: str
    category: Literal["fail", "finish", "other"]
    enabled: bool
    completion_mode: str
    delete_after_upload: bool
    pending_files: int | None = None
    pending_bytes: int | None = None
    pending_unknown: bool = False
    pending_state: str = "not-applicable"
    last_scan_at: str | None = None
    last_error: str | None = None


class LibraryArchiveJobOut(BaseModel):
    id: int
    library_id: int
    status: str
    kind: str
    total: int
    done: int
    failed: int
    bytes_total: int
    bytes_done: int
    manifest_state: str
    manifest_state_effective: str
    manifest_message_id: int | None
    cleanup: LibraryJobCleanup
    source_id: int | None = None
    watch_source_id: int | None = None
    created_at: str | None
    finished_at: str | None


class LibraryArchiveItemOut(BaseModel):
    job: LibraryArchiveJobOut
    source_id: int
    source_label: str | None = None
    source_category: Literal["fail", "finish", "other", "unknown"]
    source_exists: bool
    archive_state: str
    state_reason: str | None = None


class LibraryArchiveOut(BaseModel):
    library_id: int
    generated_at: str
    items: list[LibraryArchiveItemOut]
    total: int
    shown: int
    truncated: bool
    sources: list[LibraryArchiveSourceOut]
    pending_files: int | None
    pending_bytes: int | None
    pending_unknown: bool
    pending_state: str
    window_hours: int
    source_filter: int | None
    category_filter: str | None


class LibraryCreate(BaseModel):
    name: str = Field(min_length=1, max_length=128)
    account_id: int
    destination_id: int | None = None
    create_channel: bool = False
    channel_title: str = Field(default="", max_length=128)
    root_id: str | None = None
    writable: bool = False
    part_bytes: int = 0
    verify_mode: str = "sample"


class LibraryUpdate(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=128)
    enabled: bool | None = None
    writable: bool | None = None
    watch_dir: str | None = None
    watch_enabled: bool | None = None
    verify_mode: str | None = None
    part_bytes: int | None = None


class WatchSourceCreate(BaseModel):
    root_id: str
    subpath: str = ""
    label: str = Field(default="", max_length=128)
    target_prefix: str = Field(default="", max_length=1024)
    include_mode: Literal["video", "media", "all"] = "media"
    recursive: bool = True
    delete_after_upload: bool = True
    completion_mode: Literal["settle", "marker", "atomic"] = "marker"
    settle_seconds: int = Field(default=30, ge=0, le=3600)
    enabled: bool = True


class WatchSourceUpdate(BaseModel):
    root_id: str | None = None
    subpath: str | None = None
    label: str | None = Field(default=None, max_length=128)
    target_prefix: str | None = Field(default=None, max_length=1024)
    include_mode: Literal["video", "media", "all"] | None = None
    recursive: bool | None = None
    delete_after_upload: bool | None = None
    completion_mode: Literal["settle", "marker", "atomic"] | None = None
    settle_seconds: int | None = Field(default=None, ge=0, le=3600)
    enabled: bool | None = None


class JobCreate(BaseModel):
    library_id: int
    kind: str = "upload"
    root_id: str
    paths: list[str] = Field(default_factory=list)
    verify_mode: str | None = None


class ReindexRequest(BaseModel):
    root_id: str
    paths: list[str] = Field(default_factory=list)


class ImportRequest(BaseModel):
    mode: str = "auto"


def _mode(value: str | None) -> str:
    mode = (value or "sample").strip().lower()
    if mode not in VERIFY_MODES:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "verify_mode must be size, sample or full")
    return mode


def _part_bytes(value: int) -> int:
    size = int(value or 0)
    if size and size < uploader.MIN_PART_BYTES:
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            f"part_bytes must be 0 or at least {uploader.MIN_PART_BYTES} bytes",
        )
    return size


def _library_out(row: Library, counts: dict[str, int], total_bytes: int) -> dict:
    return {
        "id": row.id,
        "name": row.name,
        "account_id": row.account_id,
        "destination_id": row.destination_id,
        "channel_id": int(row.channel_id),
        "channel_title": row.channel_title,
        "root": row.root,
        "writable": bool(row.writable),
        "watch_dir": row.watch_dir,
        "watch_enabled": bool(row.watch_enabled),
        "part_bytes": int(row.part_bytes),
        "verify_mode": row.verify_mode,
        "enabled": bool(row.enabled),
        "dav_enabled": bool(row.dav_enabled),
        "dav_token_hint": row.dav_token_hint,
        "dav_folder": folder_name(row.name, row.id),
        "created_at": utc_iso(row.created_at),
        "updated_at": utc_iso(row.updated_at),
        "last_upload_at": utc_iso(row.last_upload_at),
        "files": counts.get(LIB_FILE_DONE, 0),
        "failed": counts.get(LIB_FILE_FAILED, 0),
        "bytes": int(total_bytes),
    }


def _manifest_state_effective(row: LibraryJob) -> str:
    """Keep legacy rows readable without pretending they were backfilled.

    ``manifest_state`` was added after the first uploads. Older done jobs have
    a real ``manifest_message_id`` but the new column still says ``none``.
    Exposing that raw value makes the API look as if no manifest was sent.
    """
    state = str(row.manifest_state or "none")
    if state == "none" and row.manifest_message_id:
        return "legacy_recorded"
    return state


def _job_option_int(row: LibraryJob, key: str) -> int | None:
    options = getattr(row, "options_json", None)
    options = options if isinstance(options, dict) else {}
    value = options.get(key)
    try:
        number = int(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 else None


def _job_origin(row: LibraryJob) -> dict | None:
    options = getattr(row, "options_json", None)
    if not isinstance(options, dict):
        return None
    raw = options.get("origin")
    if not isinstance(raw, dict):
        return None
    kind = str(raw.get("kind") or "")
    if kind == "ambiguous":
        try:
            count = int(raw.get("count") or 0)
        except (TypeError, ValueError):
            count = 0
        return {"kind": "ambiguous", "count": max(0, count)}
    if kind != "qb-handoff":
        return None
    short = str(raw.get("torrent_hash_short") or "")
    if len(short) != 12 or any(c not in "0123456789abcdefABCDEF" for c in short):
        return None

    def _int(key: str) -> int:
        try:
            return max(0, int(raw.get(key) or 0))
        except (TypeError, ValueError):
            return 0
    try:
        handoff_at = max(0.0, float(raw.get("handoff_at") or 0))
    except (TypeError, ValueError):
        handoff_at = 0.0
    return {
        "kind": "qb-handoff",
        "torrent_hash_short": short,
        "torrent_name": str(raw.get("torrent_name") or "")[:255] or None,
        "torrent_size": _int("torrent_size"),
        "added_on": _int("added_on"),
        "completed_at": _int("completed_at"),
        "handoff_at": handoff_at,
    }


def _cleanup_query(job_ids: list[int]):
    """Count exactly one cleanup category per file.

    A deleted or failed row can have no watch source/path left, so subtracting
    those flags from ``tracked`` double-counted it in the old receipt.  The
    CASE order below makes the categories mutually exclusive; ``untracked`` is
    split into unknown/no_source later using the job's ephemeral policy.
    """
    failed = and_(
        LibraryFile.source_deleted_at.is_(None),
        func.trim(func.coalesce(LibraryFile.cleanup_error, "")) != "",
    )
    # A historical cleanup decision must use the policy captured when the job
    # was created, never the current WatchSource row.  Jobs predating the
    # snapshot are explicitly policy-unknown instead of being reinterpreted.
    policy_delete = func.json_extract(
        LibraryJob.options_json, "$.cleanup_policy.delete_after_upload"
    )
    retained = and_(
        LibraryFile.source_deleted_at.is_(None),
        ~failed,
        policy_delete.is_not(None),
        policy_delete == 0,
    )
    tracked = or_(
        LibraryFile.watch_source_id.is_not(None),
        func.trim(func.coalesce(LibraryFile.source_path, "")) != "",
    )
    policy_unknown = and_(
        LibraryFile.source_deleted_at.is_(None),
        ~failed,
        ~retained,
        policy_delete.is_(None),
        tracked,
    )
    category = case(
        (LibraryFile.source_deleted_at.is_not(None), "deleted"),
        (failed, "failed"),
        (retained, "retained"),
        (policy_unknown, "policy_unknown"),
        (tracked, "waiting"),
        else_="untracked",
    )
    return (
        select(
            LibraryFile.job_id,
            func.count().label("total"),
            func.sum(case((category == "deleted", 1), else_=0)).label("deleted"),
            func.sum(case((category == "failed", 1), else_=0)).label("failed"),
            func.sum(case((category == "retained", 1), else_=0)).label("retained"),
            func.sum(case((category == "policy_unknown", 1), else_=0)).label("policy_unknown"),
            func.sum(case((category == "waiting", 1), else_=0)).label("waiting"),
            func.sum(case((category == "untracked", 1), else_=0)).label("untracked"),
        )
        .select_from(LibraryFile)
        .outerjoin(
            LibraryWatchSource,
            LibraryWatchSource.id == LibraryFile.watch_source_id,
        )
        .join(LibraryJob, LibraryJob.id == LibraryFile.job_id)
        .where(LibraryFile.job_id.in_(job_ids))
        .group_by(LibraryFile.job_id)
    )


def _cleanup_receipt(row: LibraryJob, counts: dict | None) -> dict:
    counts = counts or {}
    total = int(counts.get("total") or 0)
    deleted = int(counts.get("deleted") or 0)
    failed = int(counts.get("failed") or 0)
    retained = int(counts.get("retained") or 0)
    policy_unknown = int(counts.get("policy_unknown") or 0)
    waiting = int(counts.get("waiting") or 0)
    untracked = int(counts.get("untracked") or 0)
    options = getattr(row, "options_json", None)
    ephemeral = isinstance(options, dict) and bool(options.get("ephemeral"))
    unknown = untracked if ephemeral else 0
    no_source = untracked - unknown
    job_settled = (
        str(getattr(row, "status", "")) == LIB_JOB_DONE
        and str(getattr(row, "manifest_state", "")) == "sent"
    )
    waiting_verification = 0 if job_settled else waiting
    waiting_cleanup = waiting if job_settled else 0
    if total == 0:
        state = "empty"
    elif failed:
        state = "failed"
    elif waiting_verification:
        state = "waiting_verification"
    elif waiting_cleanup:
        state = "waiting_cleanup"
    elif policy_unknown:
        state = "historical_unknown"
    elif deleted == total:
        state = "complete"
    elif deleted:
        state = "partial"
    elif retained:
        state = "retained"
    elif unknown:
        state = "unknown"
    elif no_source:
        state = "no_source"
    else:
        state = "mixed"
    return {
        "total": total,
        "deleted": deleted,
        "waiting_verification": waiting_verification,
        "waiting_cleanup": waiting_cleanup,
        "unknown": unknown,
        "no_source": no_source,
        "retained": retained,
        "policy_unknown": policy_unknown,
        "failed": failed,
        "state": state,
    }


def _job_out(row: LibraryJob) -> dict:
    return {
        "id": row.id,
        "library_id": row.library_id,
        "kind": row.kind,
        "root": row.root,
        "paths": row.paths_json or [],
        "status": row.status,
        "total": int(row.total),
        "done": int(row.done),
        "skipped": int(row.skipped),
        "failed": int(row.failed),
        "bytes_total": int(row.bytes_total),
        "bytes_done": int(row.bytes_done),
        "error": row.error,
        "started_at": utc_iso(row.started_at),
        "finished_at": utc_iso(row.finished_at),
        "next_run_at": utc_iso(row.next_run_at),
        "manifest_message_id": row.manifest_message_id,
        "manifest_state": row.manifest_state,
        "manifest_state_effective": _manifest_state_effective(row),
        "manifest_attempts": int(row.manifest_attempts),
        "source_id": _job_option_int(row, "source_id"),
        "watch_source_id": _job_option_int(row, "watch_source_id"),
        "origin": _job_origin(row),
        "cleanup": _cleanup_receipt(row, getattr(row, "_cleanup_counts", None)),
        "created_at": utc_iso(row.created_at),
    }


def _file_out(row: LibraryFile) -> dict:
    return {
        "id": row.id,
        "library_id": row.library_id,
        "rel_path": row.rel_path,
        "name": row.name,
        "media_kind": row.media_kind,
        "size": int(row.size),
        "sha256": row.sha256,
        "status": row.status,
        "error": row.error,
        "attempts": int(row.attempts),
        "part_count": int(row.part_count),
        "mime": row.mime,
        "verified_at": utc_iso(row.verified_at),
        "uploaded_at": utc_iso(row.uploaded_at),
        "created_at": utc_iso(row.created_at),
    }


async def _get_library(db: Database, library_id: int) -> Library:
    async with db.read() as session:
        row = await session.get(Library, library_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "library not found")
    return row


async def _counts(db: Database, library_id: int) -> tuple[dict[str, int], int]:
    async with db.read() as session:
        rows = (
            await session.execute(
                select(LibraryFile.status, func.count(), func.coalesce(func.sum(LibraryFile.size), 0))
                .where(LibraryFile.library_id == library_id)
                .group_by(LibraryFile.status)
            )
        ).all()
    counts = {status_name: int(count) for status_name, count, _size in rows}
    total_bytes = sum(int(size) for status_name, _count, size in rows if status_name == LIB_FILE_DONE)
    return counts, total_bytes


async def _create_channel(runtimes: RuntimeManager, account_id: int, title: str):
    try:
        runtime = library_runtime(runtimes, account_id)
    except AccountMismatch as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    if runtime is None or runtime.client is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    try:
        updates = await runtime.client(
            functions.channels.CreateChannelRequest(
                title=title, about="tg-copy media library", megagroup=False
            )
        )
        channel = next((chat for chat in updates.chats if isinstance(chat, types.Channel)), None)
        if channel is None:
            raise RuntimeError("Telegram returned no channel")
        await runtime.client(functions.channels.GetFullChannelRequest(channel=channel))
        return channel
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"cannot create channel: {exc}") from exc


@router.get("/roots")
async def list_roots(
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    return {"roots": scanner.roots(settings.library_roots)}


@router.get("/browse")
async def browse(
    root_id: str,
    path: str = "",
    limit: int = 200,
    offset: int = 0,
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    try:
        root = scanner.find_root(settings.library_roots, root_id)
        return scanner.browse(root, path, limit=limit, offset=offset)
    except scanner.PathError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


@router.get("/libraries")
async def list_libraries(
    account_id: int | None = None,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    statement = select(Library).order_by(Library.name)
    if account_id is not None:
        statement = statement.where(Library.account_id == account_id)
    async with db.read() as session:
        rows = list((await session.scalars(statement)).all())
    result = []
    for row in rows:
        counts, total = await _counts(db, row.id)
        result.append(_library_out(row, counts, total))
    return {"items": result}


@router.post("/libraries", status_code=status.HTTP_201_CREATED)
async def create_library(
    payload: LibraryCreate,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    mode = _mode(payload.verify_mode)
    part_bytes = _part_bytes(payload.part_bytes)
    try:
        if payload.root_id:
            root = scanner.find_root(settings.library_roots, payload.root_id)
        else:
            root = settings.library_roots[0] if settings.library_roots else None
    except scanner.PathError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    if root is None:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "no library import root is configured")
    if not root.is_dir():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"library root is not available: {root}")
    async with db.read() as session:
        account = await session.get(Account, payload.account_id)
        destination = (
            await session.get(Destination, payload.destination_id)
            if payload.destination_id
            else None
        )
    if account is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "account not found")
    if destination is not None and destination.account_id != account.id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "destination belongs to another account")

    created_channel = False
    if destination is not None:
        channel_id = int(destination.channel_id)
        access_hash = int(destination.access_hash or 0)
        channel_title = destination.title
        destination_id = destination.id
    else:
        if not payload.create_channel:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "choose an existing destination or set create_channel",
            )
        channel = await _create_channel(
            runtimes, account.id, payload.channel_title or payload.name
        )
        channel_id = int(channel.id)
        access_hash = int(getattr(channel, "access_hash", 0) or 0)
        channel_title = getattr(channel, "title", None) or payload.name
        created_channel = True

    try:
        async with db.write() as session:
            row = Library(
                name=payload.name,
                account_id=account.id,
                destination_id=destination_id if destination is not None else None,
                channel_id=channel_id,
                channel_access_hash=access_hash or None,
                channel_title=channel_title,
                root=str(root),
                writable=bool(payload.writable),
                part_bytes=part_bytes,
                verify_mode=mode,
                enabled=True,
                dav_enabled=True,
            )
            session.add(row)
            await session.flush()
            if created_channel:
                destination = Destination(
                    account_id=account.id,
                    channel_id=channel_id,
                    access_hash=access_hash or None,
                    title=channel_title,
                    username=getattr(channel, "username", None),
                    can_post=True,
                    slowmode_seconds=0,
                    dismissed=False,
                    last_synced_at=now(),
                    audit_json={"created_by": "library"},
                )
                session.add(destination)
                await session.flush()
                row.destination_id = destination.id
            out = _library_out(row, {}, 0)
    except IntegrityError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "a library with this name already exists") from exc
    return out


def _library_root(row: Library, settings: Settings) -> Path:
    if row.root:
        return Path(row.root).expanduser().resolve()
    if settings.library_roots:
        return settings.library_roots[0]
    raise HTTPException(status.HTTP_400_BAD_REQUEST, "library has no host root")


def _watch_path(row: Library, settings: Settings, value: str) -> Path:
    root = _library_root(row, settings)
    raw = Path(value).expanduser()
    target = (raw if raw.is_absolute() else root / raw).resolve()
    if target == root or not target.is_relative_to(root):
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "watch_dir must be a subdirectory of the library root",
        )
    return target


def _watch_source_target(settings: Settings, root_id: str, subpath: str) -> Path:
    try:
        root = scanner.find_root(settings.watch_roots, root_id)
        rel = scanner.clean_rel(subpath)
        return scanner.resolve(root, rel)
    except scanner.PathError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc


def _watch_source_out(row: LibraryWatchSource, settings: Settings) -> dict:
    path = Path(row.path)
    root_id = ""
    subpath = ""
    for root in settings.watch_roots:
        if path == root or path.is_relative_to(root):
            root_id = scanner.root_id(root)
            subpath = "" if path == root else path.relative_to(root).as_posix()
            break
    return {
        "id": row.id,
        "library_id": row.library_id,
        "path": row.path,
        "root_id": root_id,
        "subpath": subpath,
        "label": row.label,
        "target_prefix": row.target_prefix,
        "include_mode": row.include_mode,
        "recursive": bool(row.recursive),
        "delete_after_upload": bool(row.delete_after_upload),
        "completion_mode": str(row.completion_mode or "marker"),
        "settle_seconds": int(row.settle_seconds),
        "enabled": bool(row.enabled),
        "last_scan_at": utc_iso(row.last_scan_at),
        "last_error": row.last_error,
        "created_at": utc_iso(row.created_at),
        "updated_at": utc_iso(row.updated_at),
    }


async def _ensure_library_dirs(session, library_id: int, rel_path: str) -> None:
    """Create the logical directory chain for a watch target prefix."""
    await importer.ensure_dirs(session, library_id, rel_path, include_self=True)

async def _source_or_404(db: Database, source_id: int) -> LibraryWatchSource:
    async with db.read() as session:
        row = await session.get(LibraryWatchSource, source_id)
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "watch source not found")
    return row


@router.get("/watch-roots")
async def list_watch_roots(
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    return {"roots": scanner.roots(settings.watch_roots)}


@router.get("/libraries/{library_id}/watch-sources")
async def list_watch_sources(
    library_id: int,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    await _get_library(db, library_id)
    async with db.read() as session:
        rows = list(
            (
                await session.execute(
                    select(LibraryWatchSource)
                    .where(LibraryWatchSource.library_id == library_id)
                    .order_by(LibraryWatchSource.id)
                )
            ).scalars().all()
        )
    return {"items": [_watch_source_out(row, settings) for row in rows]}


@router.post("/libraries/{library_id}/watch-sources", status_code=status.HTTP_201_CREATED)
async def create_watch_source(
    library_id: int,
    payload: WatchSourceCreate,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    await _get_library(db, library_id)
    target = _watch_source_target(settings, payload.root_id, payload.subpath)
    try:
        await asyncio.to_thread(target.mkdir, parents=True, exist_ok=True)
    except OSError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"cannot create watch path: {exc}") from exc
    if not target.is_dir():
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "watch path is not a directory")
    try:
        prefix = scanner.clean_rel(payload.target_prefix)
    except scanner.PathError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    try:
        async with db.write() as session:
            row = LibraryWatchSource(
                library_id=library_id,
                path=str(target),
                label=payload.label.strip() or target.name or "watch",
                target_prefix=prefix,
                include_mode=payload.include_mode,
                recursive=bool(payload.recursive),
                delete_after_upload=bool(payload.delete_after_upload),
                completion_mode=payload.completion_mode,
                settle_seconds=int(payload.settle_seconds),
                enabled=bool(payload.enabled),
                last_error="",
            )
            session.add(row)
            await session.flush()
            await _ensure_library_dirs(session, library_id, prefix)
            out = _watch_source_out(row, settings)
    except IntegrityError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "this watch path is already used") from exc
    return out


@router.patch("/watch-sources/{source_id}")
async def update_watch_source(
    source_id: int,
    payload: WatchSourceUpdate,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    await _source_or_404(db, source_id)
    target: Path | None = None
    if payload.root_id is not None or payload.subpath is not None:
        if not payload.root_id:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "root_id is required")
        target = _watch_source_target(settings, payload.root_id, payload.subpath or "")
        try:
            await asyncio.to_thread(target.mkdir, parents=True, exist_ok=True)
        except OSError as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"cannot create watch path: {exc}") from exc
        if not target.is_dir():
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "watch path is not a directory")
    try:
        async with db.write() as session:
            current = await session.get(LibraryWatchSource, source_id)
            if current is None:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "watch source not found")
            if target is not None:
                current.path = str(target)
            if payload.label is not None:
                current.label = payload.label.strip() or Path(current.path).name or "watch"
            if payload.target_prefix is not None:
                try:
                    current.target_prefix = scanner.clean_rel(payload.target_prefix)
                except scanner.PathError as exc:
                    raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
            if payload.include_mode is not None:
                current.include_mode = payload.include_mode
            if payload.recursive is not None:
                current.recursive = payload.recursive
            if payload.delete_after_upload is not None:
                current.delete_after_upload = payload.delete_after_upload
            if payload.completion_mode is not None:
                current.completion_mode = payload.completion_mode
            if payload.settle_seconds is not None:
                current.settle_seconds = int(payload.settle_seconds)
            if payload.enabled is not None:
                current.enabled = payload.enabled
            current.last_error = ""
            await session.flush()
            if payload.target_prefix is not None:
                await _ensure_library_dirs(
                    session, current.library_id, current.target_prefix
                )
            out = _watch_source_out(current, settings)
    except IntegrityError as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, "this watch path is already used") from exc
    return out


@router.delete("/watch-sources/{source_id}")
async def delete_watch_source(
    source_id: int,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    async with db.write() as session:
        row = await session.get(LibraryWatchSource, source_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "watch source not found")
        await session.delete(row)
    return {"ok": True}


@router.patch("/libraries/{library_id}")
async def update_library(
    library_id: int,
    payload: LibraryUpdate,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    async with db.write() as session:
        row = await session.get(Library, library_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "library not found")
        if payload.name is not None:
            row.name = payload.name
        if payload.enabled is not None:
            row.enabled = payload.enabled
        if payload.writable is not None:
            row.writable = payload.writable
        if payload.watch_dir is not None:
            value = payload.watch_dir.strip()
            if not value:
                row.watch_dir = ""
                row.watch_enabled = False
            else:
                target = _watch_path(row, settings, value)
                try:
                    await asyncio.to_thread(target.mkdir, parents=True, exist_ok=True)
                except OSError as exc:
                    raise HTTPException(
                        status.HTTP_400_BAD_REQUEST,
                        f"cannot create watch_dir: {exc}",
                    ) from exc
                if not target.is_dir():
                    raise HTTPException(status.HTTP_400_BAD_REQUEST, "watch_dir is not a directory")
                row.watch_dir = str(target)
        if payload.watch_enabled is not None:
            row.watch_enabled = payload.watch_enabled
        if row.watch_enabled and not row.watch_dir:
            raise HTTPException(
                status.HTTP_400_BAD_REQUEST,
                "set watch_dir before enabling auto upload",
            )
        if payload.verify_mode is not None:
            row.verify_mode = _mode(payload.verify_mode)
        if payload.part_bytes is not None:
            row.part_bytes = _part_bytes(payload.part_bytes)
        await session.flush()
    counts, total = await _counts(db, library_id)
    return _library_out(row, counts, total)


async def _delete_telegram_channel(runtimes: RuntimeManager, row: Library) -> None:
    try:
        runtime = library_runtime(runtimes, row.account_id)
    except AccountMismatch as exc:
        raise HTTPException(status.HTTP_409_CONFLICT, str(exc)) from exc
    if runtime is None or runtime.client is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    client = runtime.client
    try:
        if row.channel_access_hash:
            peer = types.InputPeerChannel(int(row.channel_id), int(row.channel_access_hash))
        else:
            peer = await client.get_entity(types.PeerChannel(int(row.channel_id)))
        await client(functions.channels.DeleteChannelRequest(channel=peer))
    except (errors.ChannelInvalidError, errors.ChannelPrivateError):
        # Already gone: the desired end state is reached.
        return
    except errors.FloodError as exc:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            f"Telegram flood wait: {int(getattr(exc, 'seconds', 0) or 0)}s",
        ) from exc
    except errors.ChatAdminRequiredError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            "the account is not allowed to delete this channel",
        ) from exc
    except errors.RPCError as exc:
        raise HTTPException(
            status.HTTP_409_CONFLICT,
            f"cannot delete Telegram channel: {exc}",
        ) from exc


@router.delete("/libraries/{library_id}")
async def delete_library(
    library_id: int,
    delete_channel: bool = True,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    async with db.read() as session:
        row = await session.get(Library, library_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "library not found")
        active = (
            await session.execute(
                select(func.count())
                .select_from(LibraryJob)
                .where(LibraryJob.library_id == library_id, LibraryJob.status.in_(ACTIVE_JOB_STATUSES))
            )
        ).scalar_one()
        if active:
            raise HTTPException(status.HTTP_409_CONFLICT, "stop or finish the running job first")
        if delete_channel and row.destination_id:
            routes = (
                await session.execute(
                    select(func.count())
                    .select_from(Route)
                    .where(Route.destination_id == row.destination_id)
                )
            ).scalar_one()
            other_libraries = (
                await session.execute(
                    select(func.count())
                    .select_from(Library)
                    .where(Library.destination_id == row.destination_id, Library.id != library_id)
                )
            ).scalar_one()
            if routes or other_libraries:
                raise HTTPException(
                    status.HTTP_409_CONFLICT,
                    "channel is still used by routes or another library; detach it first or keep the channel",
                )
    channel_deleted = False
    if delete_channel:
        await _delete_telegram_channel(runtimes, row)
        channel_deleted = True
    async with db.write() as session:
        current = await session.get(Library, library_id)
        if current is None:
            return {"ok": True, "channel_deleted": channel_deleted}
        destination_id = current.destination_id
        file_ids = select(LibraryFile.id).where(LibraryFile.library_id == library_id)
        await session.execute(delete(LibraryPart).where(LibraryPart.file_id.in_(file_ids)))
        await session.execute(delete(LibraryFile).where(LibraryFile.library_id == library_id))
        await session.execute(delete(LibraryJob).where(LibraryJob.library_id == library_id))
        await session.execute(delete(LibraryDir).where(LibraryDir.library_id == library_id))
        await session.execute(delete(LibraryTraffic).where(LibraryTraffic.library_id == library_id))
        await session.delete(current)
        await session.flush()
        if channel_deleted and destination_id:
            routes = (
                await session.execute(
                    select(func.count()).select_from(Route).where(Route.destination_id == destination_id)
                )
            ).scalar_one()
            libraries = (
                await session.execute(
                    select(func.count()).select_from(Library).where(Library.destination_id == destination_id)
                )
            ).scalar_one()
            if not routes and not libraries:
                destination = await session.get(Destination, destination_id)
                if destination is not None:
                    await session.delete(destination)
    return {"ok": True, "channel_deleted": channel_deleted}


@router.get("/dav")
async def dav_status(
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    async with db.read() as session:
        row = await session.get(AppSetting, GLOBAL_TOKEN_KEY)
    value = dict(row.value or {}) if row is not None else {}
    return {
        "username": settings.library_dav_username,
        "url": "/dav/",
        "hint": str(value.get("hint") or ""),
        "enabled": bool(value.get("hash")),
        "write_enabled": bool(settings.library_write_enabled),
    }


@router.post("/dav-token")
async def rotate_global_token(
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    async with db.write() as session:
        row = await session.get(AppSetting, GLOBAL_TOKEN_KEY)
        if row is None:
            session.add(
                AppSetting(
                    key=GLOBAL_TOKEN_KEY,
                    value={"hash": digest, "hint": token[:6]},
                )
            )
        else:
            row.value = {"hash": digest, "hint": token[:6]}
            row.updated_at = now()
    return {
        "token": token,
        "username": settings.library_dav_username,
        "url": "/dav/",
        "hint": token[:6],
    }


@router.post("/libraries/{library_id}/token")
async def rotate_token(
    library_id: int,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    token = secrets.token_urlsafe(32)
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    async with db.write() as session:
        row = await session.get(Library, library_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "library not found")
        row.dav_token_hash = digest
        row.dav_token_hint = token[:6]
        row.dav_enabled = True
    return {
        "token": token,
        "username": settings.library_dav_username,
        "url": f"/dav/{library_id}/",
        "hint": token[:6],
    }


@router.get("/libraries/{library_id}/stats")
async def library_stats(
    library_id: int,
    request: Request,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    await _get_library(db, library_id)
    counts, total = await _counts(db, library_id)
    async with db.read() as session:
        last_job = (
            await session.execute(
                select(LibraryJob)
                .where(LibraryJob.library_id == library_id)
                .order_by(LibraryJob.id.desc())
                .limit(1)
            )
        ).scalars().first()
        if last_job is not None:
            raw = (await session.execute(_cleanup_query([last_job.id]))).mappings().first()
            last_job._cleanup_counts = dict(raw) if raw is not None else {}
    cache = getattr(request.app.state, "library_cache", None)
    return {
        "files": counts,
        "bytes": total,
        "last_job": _job_out(last_job) if last_job is not None else None,
        "cache": cache.stats() if cache is not None else {},
    }


def _root_for(db: Database, settings: Settings, library_id: int, rel: str, root_id: str | None):
    try:
        if root_id:
            return scanner.find_root(settings.library_roots, root_id)
    except scanner.PathError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    for root in settings.library_roots:
        if (root / rel).exists():
            return root
    raise HTTPException(status.HTTP_400_BAD_REQUEST, "root_id is required for this library")


def _archive_source_category(row: LibraryWatchSource) -> str:
    path = str(row.path or "").replace("\\", "/").lower()
    label = str(row.label or "").lower()
    prefix = str(row.target_prefix or "").lower()
    if (
        "/fail" in path
        or "fail" in label
        or "失败" in label
        or prefix.startswith("fail")
    ):
        return "fail"
    if path.rstrip("/").endswith("/finish") or "finish" in label or "完成" in label:
        return "finish"
    return "other"


async def _archive_pending(row: LibraryWatchSource, category: str) -> dict:
    if category != "fail":
        return {
            "pending_files": None,
            "pending_bytes": None,
            "pending_unknown": False,
            "pending_state": "not-applicable",
        }
    path = Path(row.path)
    try:
        exists = await asyncio.to_thread(path.is_dir)
    except OSError:
        exists = False
    if not exists:
        return {
            "pending_files": None,
            "pending_bytes": None,
            "pending_unknown": True,
            "pending_state": "unavailable",
        }
    try:
        items = await asyncio.to_thread(
            scanner.scan_source,
            path,
            include_mode=row.include_mode or "video",
            recursive=bool(row.recursive),
            max_files=501,
        )
    except OSError:
        return {
            "pending_files": None,
            "pending_bytes": None,
            "pending_unknown": True,
            "pending_state": "unavailable",
        }
    if len(items) > 500:
        lower = items[:500]
        return {
            "pending_files": 500,
            "pending_bytes": sum(int(item.size) for item in lower),
            "pending_unknown": True,
            "pending_state": "truncated",
        }
    return {
        "pending_files": len(items),
        "pending_bytes": sum(int(item.size) for item in items),
        "pending_unknown": False,
        "pending_state": "known",
    }


def _archive_state(row: LibraryJob, cleanup: dict) -> tuple[str, str | None]:
    status = str(row.status or "")
    if status in ACTIVE_JOB_STATUSES:
        if status == LIB_JOB_PAUSED:
            return "paused", "job-paused"
        if status == LIB_JOB_QUEUED:
            return "queued", "job-queued"
        if status == LIB_JOB_SCANNING:
            return "scanning", "job-scanning"
        return "uploading", "job-running"
    if status == LIB_JOB_FAILED:
        return "failed", "job-failed"
    if status == LIB_JOB_CANCELLED:
        return "cancelled", "job-cancelled"
    if status != LIB_JOB_DONE:
        return "unknown", "job-status-unknown"
    manifest = _manifest_state_effective(row)
    if manifest == "sent":
        state = str(cleanup.get("state") or "unknown")
        mapping = {
            "complete": "complete",
            "partial": "partial",
            "waiting_cleanup": "waiting_cleanup",
            "waiting_verification": "verifying",
            "failed": "cleanup_failed",
            "retained": "retained",
            "historical_unknown": "historical_unknown",
            "unknown": "unknown",
            "no_source": "no_source",
            "empty": "empty",
            "mixed": "mixed",
        }
        return mapping.get(state, "unknown"), state
    if manifest == "failed":
        return "manifest_failed", "manifest-failed"
    if manifest in {"none", "pending"}:
        return "waiting_manifest", "manifest-" + manifest
    if manifest == "legacy_recorded":
        return "manifest_unknown", "manifest-legacy-recorded"
    return "manifest_unknown", "manifest-" + manifest


def _archive_job_out(row: LibraryJob, cleanup: dict) -> LibraryArchiveJobOut:
    return LibraryArchiveJobOut(
        id=row.id,
        library_id=row.library_id,
        status=row.status,
        kind=row.kind,
        total=int(row.total),
        done=int(row.done),
        failed=int(row.failed),
        bytes_total=int(row.bytes_total),
        bytes_done=int(row.bytes_done),
        manifest_state=str(row.manifest_state or "none"),
        manifest_state_effective=_manifest_state_effective(row),
        manifest_message_id=row.manifest_message_id,
        cleanup=LibraryJobCleanup(**cleanup),
        source_id=_job_option_int(row, "source_id"),
        watch_source_id=_job_option_int(row, "watch_source_id"),
        created_at=utc_iso(row.created_at),
        finished_at=utc_iso(row.finished_at),
    )


@router.get(
    "/libraries/{library_id}/archive-receipts",
    response_model=LibraryArchiveOut,
)
async def list_archive_receipts(
    library_id: int,
    source_id: int | None = Query(default=None, ge=1),
    category: Literal["fail", "finish", "other", "unknown"] | None = None,
    hours: int = Query(default=168, ge=1, le=720),
    limit: int = Query(default=20, ge=1, le=50),
    offset: int = Query(default=0, ge=0, le=1000),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    await _get_library(db, library_id)
    async with db.read() as session:
        source_rows = list(
            (
                await session.execute(
                    select(LibraryWatchSource)
                    .where(LibraryWatchSource.library_id == library_id)
                    .order_by(LibraryWatchSource.id)
                )
            ).scalars().all()
        )
        job_rows = list(
            (
                await session.execute(
                    select(LibraryJob)
                    .where(LibraryJob.library_id == library_id)
                    .order_by(LibraryJob.id.desc())
                    .limit(500)
                )
            ).scalars().all()
        )
    sources: list[LibraryArchiveSourceOut] = []
    source_map: dict[int, LibraryWatchSource] = {}
    source_categories: dict[int, str] = {}
    for row in source_rows:
        source_map[int(row.id)] = row
        source_category = _archive_source_category(row)
        source_categories[int(row.id)] = source_category
        pending = await _archive_pending(row, source_category)
        sources.append(
            LibraryArchiveSourceOut(
                id=int(row.id),
                label=str(row.label or f"自动源 #{row.id}"),
                category=source_category,
                enabled=bool(row.enabled),
                completion_mode=str(row.completion_mode or "marker"),
                delete_after_upload=bool(row.delete_after_upload),
                pending_files=pending["pending_files"],
                pending_bytes=pending["pending_bytes"],
                pending_unknown=bool(pending["pending_unknown"]),
                pending_state=str(pending["pending_state"]),
                last_scan_at=utc_iso(row.last_scan_at),
                # Never forward raw filesystem error text (it may contain host
                # paths). The UI only needs to know that a source last errored.
                last_error="error" if row.last_error else None,
            )
        )

    cutoff = now() - timedelta(hours=hours)
    selected: list[tuple[LibraryJob, int, dict]] = []
    seen_jobs = 0
    jobs_truncated = False
    for row in job_rows:
        sid = _job_option_int(row, "watch_source_id") or _job_option_int(row, "source_id")
        if sid is None:
            continue
        if source_id is not None and sid != source_id:
            continue
        source = source_map.get(sid)
        row_category = source_categories.get(sid, "unknown")
        if category is not None and row_category != category:
            continue
        if row.created_at is None or row.created_at < cutoff:
            continue
        seen_jobs += 1
        selected.append((row, sid, {"category": row_category}))
    if len(job_rows) >= 500:
        jobs_truncated = True

    page = selected[offset : offset + limit]
    cleanup_rows: dict[int, dict] = {}
    if page:
        async with db.read() as session:
            result = await session.execute(_cleanup_query([row.id for row, _, _ in page]))
            for raw in result.mappings():
                cleanup_rows[int(raw["job_id"])] = dict(raw)

    items: list[LibraryArchiveItemOut] = []
    for row, sid, meta in page:
        source = source_map.get(sid)
        cleanup = _cleanup_receipt(row, cleanup_rows.get(int(row.id)))
        state, reason = _archive_state(row, cleanup)
        items.append(
            LibraryArchiveItemOut(
                job=_archive_job_out(row, cleanup),
                source_id=sid,
                source_label=str(source.label) if source is not None and source.label else None,
                source_category=meta["category"],
                source_exists=source is not None,
                archive_state=state,
                state_reason=reason,
            )
        )

    pending_applicable = category in (None, "fail")
    fail_sources = [
        source
        for source in sources
        if source.category == "fail" and (source_id is None or source.id == source_id)
    ]
    if not pending_applicable:
        pending_files = None
        pending_bytes = None
        pending_unknown = False
        pending_state = "unknown"
    elif not fail_sources:
        pending_files = None
        pending_bytes = None
        pending_unknown = True
        pending_state = "no-source"
    else:
        pending_known = [source for source in fail_sources if source.pending_files is not None]
        pending_unknown = any(source.pending_unknown for source in fail_sources)
        pending_files = sum(int(source.pending_files or 0) for source in pending_known)
        pending_bytes = sum(int(source.pending_bytes or 0) for source in pending_known)
        if pending_unknown:
            pending_state = "unknown"
        elif any(source.pending_state == "truncated" for source in fail_sources):
            pending_state = "truncated"
        elif len(pending_known) != len(fail_sources):
            pending_state = "unknown"
        else:
            pending_state = "known"
    return LibraryArchiveOut(
        library_id=library_id,
        generated_at=utc_iso(now()),
        items=items,
        total=seen_jobs,
        shown=len(items),
        truncated=jobs_truncated or seen_jobs > len(items),
        sources=sources,
        pending_files=pending_files,
        pending_bytes=pending_bytes,
        pending_unknown=pending_unknown,
        pending_state=pending_state,
        window_hours=hours,
        source_filter=source_id,
        category_filter=category,
    )


@router.post("/jobs", status_code=status.HTTP_201_CREATED)
async def create_job(
    payload: JobCreate,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    if payload.kind not in JOB_KINDS:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "unknown job kind")
    await _get_library(db, payload.library_id)
    try:
        root = scanner.find_root(settings.library_roots, payload.root_id)
        paths = [scanner.clean_rel(item) for item in payload.paths if scanner.clean_rel(item)]
    except scanner.PathError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    options = {}
    if payload.verify_mode is not None:
        options["verify_mode"] = _mode(payload.verify_mode)
    async with db.write() as session:
        job = LibraryJob(
            library_id=payload.library_id,
            kind=payload.kind,
            root=str(root),
            paths_json=paths,
            options_json=options or None,
            status=LIB_JOB_QUEUED,
            next_run_at=now(),
        )
        session.add(job)
        await session.flush()
        out = _job_out(job)
    return out


@router.get("/jobs", response_model=LibraryJobsOut)
async def list_jobs(
    library_id: int,
    limit: int = 50,
    offset: int = 0,
    anchor_id: int | None = None,
    status_filter: JobStatusFilter | None = Query(None, alias="status"),
    kind_filter: JobKindFilter | None = Query(None, alias="kind"),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Return one bounded page and the total for the same library.

    ``id`` is the only sort key. Callers that need stable later pages pass the
    newest id from their first page as ``anchor_id``; the page set is then
    frozen below that id while new jobs are created. The total is intentionally
    scoped to ``library_id`` (and to the anchor when present) and comes from the
    same read transaction as the page; it is not a global count.
    """
    page_limit = max(1, min(int(limit), 200))
    page_offset = max(0, int(offset))
    where = LibraryJob.library_id == library_id
    if anchor_id is not None:
        # Freeze the set at the newest id seen on the first page. New jobs
        # inserted while the operator is paging must not shift later pages.
        where = where & (LibraryJob.id <= anchor_id)
    if status_filter is not None:
        where = where & (LibraryJob.status == status_filter)
    if kind_filter is not None:
        where = where & (LibraryJob.kind == kind_filter)
    async with db.read() as session:
        total = int(
            (await session.scalar(select(func.count()).select_from(LibraryJob).where(where)))
            or 0
        )
        rows = list(
            (
                await session.scalars(
                    select(LibraryJob)
                    .where(where)
                    .order_by(LibraryJob.id.desc())
                    .offset(page_offset)
                    .limit(page_limit)
                )
            ).all()
        )
        job_ids = [int(row.id) for row in rows]
        cleanup_counts: dict[int, dict] = {}
        if job_ids:
            for raw in (await session.execute(_cleanup_query(job_ids))).mappings():
                cleanup_counts[int(raw["job_id"])] = dict(raw)
        for row in rows:
            row._cleanup_counts = cleanup_counts.get(int(row.id), {})
    return {
        "items": [_job_out(row) for row in rows],
        "total": total,
        "limit": page_limit,
        "offset": page_offset,
    }


@router.get("/jobs/{job_id}", response_model=LibraryJobOut)
async def get_job(job_id: int, db: Database = Depends(get_db), _user=Depends(current_user)):
    async with db.read() as session:
        row = await session.get(LibraryJob, job_id)
        if row is not None:
            raw = (await session.execute(_cleanup_query([job_id]))).mappings().first()
            row._cleanup_counts = dict(raw) if raw is not None else {}
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
    return _job_out(row)


async def _job_action(job_id: int, action: str, db: Database) -> dict:
    async with db.write() as session:
        row = await session.get(LibraryJob, job_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "job not found")
        if action == "pause":
            if row.status not in {LIB_JOB_QUEUED, LIB_JOB_SCANNING, LIB_JOB_RUNNING}:
                raise HTTPException(status.HTTP_409_CONFLICT, "only a queued or running job can pause")
            row.status = LIB_JOB_PAUSED
        elif action == "resume":
            if row.status != LIB_JOB_PAUSED:
                raise HTTPException(status.HTTP_409_CONFLICT, "only a paused job can resume")
            row.status = LIB_JOB_QUEUED
            row.next_run_at = now()
        elif action == "cancel":
            if row.status in {LIB_JOB_DONE, LIB_JOB_FAILED, LIB_JOB_CANCELLED}:
                raise HTTPException(status.HTTP_409_CONFLICT, "job is already finished")
            row.status = LIB_JOB_CANCELLED
            row.finished_at = now()
        else:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "unknown action")
        await session.flush()
        return _job_out(row)


@router.post("/jobs/{job_id}/pause")
async def pause_job(job_id: int, db: Database = Depends(get_db), _user=Depends(current_user)):
    return await _job_action(job_id, "pause", db)


@router.post("/jobs/{job_id}/resume")
async def resume_job(job_id: int, db: Database = Depends(get_db), _user=Depends(current_user)):
    return await _job_action(job_id, "resume", db)


@router.post("/jobs/{job_id}/cancel")
async def cancel_job(job_id: int, db: Database = Depends(get_db), _user=Depends(current_user)):
    return await _job_action(job_id, "cancel", db)


@router.get("/entries")
async def list_entries(
    library_id: int,
    q: str = "",
    status_filter: str = "",
    limit: int = 100,
    offset: int = 0,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    await _get_library(db, library_id)
    async with db.read() as session:
        statement = select(LibraryFile).where(LibraryFile.library_id == library_id)
        if q.strip():
            needle = f"%{q.strip()}%"
            statement = statement.where(
                or_(LibraryFile.rel_path.ilike(needle), LibraryFile.name.ilike(needle))
            )
        if status_filter.strip():
            statement = statement.where(LibraryFile.status == status_filter.strip())
        total = (
            await session.execute(
                select(func.count()).select_from(statement.subquery())
            )
        ).scalar_one()
        rows = list(
            (
                await session.scalars(
                    statement.order_by(LibraryFile.rel_path)
                    .offset(max(0, offset))
                    .limit(max(1, min(limit, 500)))
                )
            ).all()
        )
    return {"total": int(total), "items": [_file_out(row) for row in rows]}


@router.post("/entries/{file_id}/verify")
async def verify_entry(
    file_id: int,
    root_id: str | None = None,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    async with db.read() as session:
        row = await session.get(LibraryFile, file_id)
        library = await session.get(Library, row.library_id) if row is not None else None
    if row is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "entry not found")
    if library is not None and library.root and Path(library.root).is_dir():
        root = Path(library.root)
    else:
        root = _root_for(db, settings, row.library_id, row.rel_path, root_id)
    async with db.write() as session:
        job = LibraryJob(
            library_id=row.library_id,
            kind="verify",
            root=str(root),
            paths_json=[row.rel_path],
            options_json=None,
            status=LIB_JOB_QUEUED,
            next_run_at=now(),
        )
        session.add(job)
        await session.flush()
        return _job_out(job)


@router.delete("/entries/{file_id}")
async def delete_entry(
    file_id: int,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    async with db.write() as session:
        row = await session.get(LibraryFile, file_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "entry not found")
        await session.execute(delete(LibraryPart).where(LibraryPart.file_id == file_id))
        await session.delete(row)
    return {"ok": True}


@router.post("/libraries/{library_id}/import", status_code=status.HTTP_201_CREATED)
async def import_library(
    library_id: int,
    payload: ImportRequest,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Queue a rebuild of this library's index from its existing channel."""
    mode = (payload.mode or "auto").strip().lower()
    if mode not in {"auto", "manifest", "scan"}:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "mode must be auto, manifest or scan")
    library = await _get_library(db, library_id)
    if not library.channel_id:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "library has no Telegram channel")
    root_value = library.root or (str(settings.library_roots[0]) if settings.library_roots else "")
    if not root_value:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "no library root is configured")
    try:
        root = Path(root_value).expanduser().resolve()
    except OSError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"invalid library root: {exc}") from exc
    configured = {path.resolve() for path in settings.library_roots}
    if root not in configured:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, "library root is not configured")
    await asyncio.to_thread(root.mkdir, parents=True, exist_ok=True)
    async with db.write() as session:
        job = LibraryJob(
            library_id=library_id,
            kind="import",
            root=str(root),
            paths_json=[],
            options_json={"mode": mode},
            status=LIB_JOB_QUEUED,
            next_run_at=now(),
        )
        session.add(job)
        await session.flush()
        return _job_out(job)


@router.post("/libraries/{library_id}/reindex", status_code=status.HTTP_201_CREATED)
async def reindex_library(
    library_id: int,
    payload: ReindexRequest,
    settings: Settings = Depends(get_app_config),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    await _get_library(db, library_id)
    try:
        root = scanner.find_root(settings.library_roots, payload.root_id)
        paths = [scanner.clean_rel(item) for item in payload.paths if scanner.clean_rel(item)]
    except scanner.PathError as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    async with db.write() as session:
        job = LibraryJob(
            library_id=library_id,
            kind="reindex",
            root=str(root),
            paths_json=paths,
            options_json=None,
            status=LIB_JOB_QUEUED,
            next_run_at=now(),
        )
        session.add(job)
        await session.flush()
        return _job_out(job)
