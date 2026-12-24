"""System introspection and online backup.

Two things the operator cannot get from the Telegram side: is this process the only
one running, and how do I take a copy of the database without stopping it.
"""
from __future__ import annotations

import asyncio
import platform
import shutil
import sys
import tempfile
from datetime import datetime
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, status
from fastapi.responses import FileResponse
from pydantic import ValidationError
from sqlalchemy import func, select
from starlette.background import BackgroundTask

from app.api.deps import current_user, get_app_config, get_db, get_runtimes
from app.api.schemas import (
    BackupCreateOut,
    BackupDeleteOut,
    BackupListOut,
    StoragePolicyOut,
    StoragePolicySnapshotOut,
    SystemInfoOut,
)
from app.config import Settings
from app.db.models import (
    D_PENDING,
    Account,
    Delivery,
    Destination,
    Route,
    Source,
)
from app.db.session import Database
from app.obs import backup as backup_store
from app.obs import disk as disk_probe
from app.obs import storage_status
from app.utils import now, utc_iso

router = APIRouter(prefix="/api/system", tags=["system"])

# One download copy at a time: each copy duplicates the whole SQLite database
# into /tmp, so two concurrent requests could exhaust the container's scratch
# space even though each one passes the free-space check on its own.
_download_guard = asyncio.Lock()
_DOWNLOAD_TEMP_PREFIX = "tgcopy-backup-"
_DOWNLOAD_TEMP_MAX_AGE = 24 * 3600


def _count(session, model, *where):
    stmt = select(func.count()).select_from(model)
    if where:
        stmt = stmt.where(*where)
    return stmt


@router.get("/info", response_model=SystemInfoOut)
async def system_info(
    request: Request,
    db: Database = Depends(get_db),
    settings: Settings = Depends(get_app_config),
    runtimes=Depends(get_runtimes),
    _user=Depends(current_user),
):
    async with db.read() as session:
        accounts = (await session.scalar(_count(session, Account))) or 0
        sources = (await session.scalar(_count(session, Source))) or 0
        destinations = (await session.scalar(_count(session, Destination))) or 0
        routes = (await session.scalar(_count(session, Route))) or 0
        deliveries = (await session.scalar(_count(session, Delivery))) or 0
        pending = (await session.scalar(_count(session, Delivery, Delivery.status == D_PENDING))) or 0
    db_file = settings.db_file
    # Same probe the traffic page uses, so the two pages can never disagree.
    disk = disk_probe.volume(Path(settings.data_dir))
    started_at = getattr(request.app.state, "started_at", None)
    lock_path = settings.instance_lock_path
    lock_owner = ""
    if lock_path.is_file():
        lock_owner = lock_path.read_text(encoding="utf-8").strip()
    return {
        "version": getattr(request.app.state, "version", ""),
        "python": sys.version.split()[0],
        "platform": platform.platform(),
        "started_at": utc_iso(started_at) if started_at else None,
        "uptime_seconds": int((now() - started_at).total_seconds()) if started_at else 0,
        "data_dir": str(settings.data_dir),
        "database": {
            "url": settings.db_url,
            "file": str(db_file) if db_file else None,
            "size_bytes": db_file.stat().st_size if db_file and db_file.is_file() else 0,
            "server": db_file is None,
        },
        "disk": {
            "total_bytes": disk["total"],
            "free_bytes": disk["free"],
            "used_bytes": disk["used"],
            "percent": disk["percent"],
            "tone": disk["tone"],
        },
        "counts": {
            "accounts": accounts,
            "sources": sources,
            "destinations": destinations,
            "routes": routes,
            "deliveries": deliveries,
            "pending": pending,
        },
        "instance": {
            "lock": str(lock_path),
            "owner": lock_owner,
            "multi_instance_allowed": settings.allow_multi_instance,
        },
        "api": {"api_id": settings.telegram_api_id, "public_api": settings.uses_public_api},
        # Proof that the periodic cleanup actually runs, and what it removed.
        "maintenance": getattr(runtimes, "maintenance", {}),
        # Same idea for the database copies: an empty folder should be visible, and
        # a restart must not hide the copies already on disk.
        "backups": (await _backup_state(settings, runtimes))["state"],
    }


@router.get("/storage-policy", response_model=StoragePolicyOut)
async def storage_policy(
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    """Read-only view of the host storage snapshot; never touches Docker."""
    result = storage_status.read_storage_status(settings.data_dir)
    snapshot = None
    if result["raw"] is not None:
        try:
            snapshot = StoragePolicySnapshotOut.model_validate(result["raw"])
        except ValidationError:
            result = {
                **result,
                "state": "invalid",
                "message": "存储状态快照内容不符合约定格式",
                "raw": None,
            }
    return {
        "state": result["state"],
        "message": result["message"],
        "generated_at": result["generated_at"],
        "age_seconds": result["age_seconds"],
        "stale_after_seconds": result["stale_after_seconds"],
        "reasons": result["reasons"],
        "partial_reasons": result["partial_reasons"],
        "snapshot": snapshot,
    }


def _prune_download_dirs(now_ts: float | None = None) -> None:
    """Remove download copies left behind by a killed process."""
    import os

    root = Path(tempfile.gettempdir())
    cutoff = (now_ts if now_ts is not None else datetime.now().timestamp()) - _DOWNLOAD_TEMP_MAX_AGE
    try:
        entries = list(os.scandir(root))
    except OSError:
        return
    for entry in entries:
        if not entry.name.startswith(_DOWNLOAD_TEMP_PREFIX):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
            if not entry.is_dir(follow_symlinks=False) or st.st_uid != os.geteuid():
                continue
            if st.st_mtime > cutoff:
                continue
            shutil.rmtree(entry.path, ignore_errors=True)
        except OSError:
            continue


@router.get("/backup")
async def download_backup(
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    source = settings.db_file
    if source is None or not source.is_file():
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "只有 SQLite 数据库支持在线备份；Postgres 请使用 pg_dump",
        )
    if _download_guard.locked():
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS,
            "另一个备份下载正在生成，请稍后重试",
        )
    await _download_guard.acquire()
    _prune_download_dirs()
    workdir = Path(tempfile.mkdtemp(prefix=_DOWNLOAD_TEMP_PREFIX))
    # Local time in the file name: the operator reading the download folder thinks
    # in the container's timezone (TZ), not in UTC.
    target = workdir / f"tgcopy-{datetime.now():%Y%m%d-%H%M%S}.db"
    try:
        free = shutil.disk_usage(workdir).free
        needed = int(source.stat().st_size) * 2 + 64 * 1024 * 1024
        if free < needed:
            raise HTTPException(
                status.HTTP_507_INSUFFICIENT_STORAGE,
                "临时空间不足，无法生成下载副本",
            )
        await backup_store.copy(source, target)
    except BaseException:
        shutil.rmtree(workdir, ignore_errors=True)
        _download_guard.release()
        raise

    released = False

    def cleanup() -> None:
        nonlocal released
        if released:
            return
        released = True
        shutil.rmtree(workdir, ignore_errors=True)
        _download_guard.release()

    return FileResponse(
        target,
        filename=target.name,
        media_type="application/octet-stream",
        background=BackgroundTask(cleanup),
    )


async def _backup_state(settings: Settings, runtimes) -> dict:
    """The copies on disk, plus the little only this process knows.

    The in-memory state starts empty on every restart, so a fresh container would
    claim "never ran" while six copies sit on disk. The files are the authority;
    the state only adds what the files cannot say (an error from the last attempt).
    """
    root = backup_store.folder(settings)
    items = await asyncio.to_thread(backup_store.list_backups, root)
    state = dict(getattr(runtimes, "backups", {}) or {})
    if items and not state.get("last_run"):
        state["last_file"] = items[0]["name"]
        state["last_run"] = items[0]["at"]
        state["last_bytes"] = items[0]["bytes"]
    return {"folder": str(root), "items": items, "state": state}


@router.get("/backups", response_model=BackupListOut)
async def list_backups(
    settings: Settings = Depends(get_app_config),
    runtimes=Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Automatic copies on disk, plus whether the schedule is even running."""
    described = await _backup_state(settings, runtimes)
    root = backup_store.folder(settings)
    items = described["items"]
    state = described["state"]
    return {
        "folder": str(root),
        "enabled": float(getattr(settings, "backup_interval", 0.0) or 0.0) > 0,
        "interval": float(getattr(settings, "backup_interval", 0.0) or 0.0),
        "keep": int(getattr(settings, "backup_keep", 0) or 0),
        "total_bytes": sum(int(item["bytes"]) for item in items),
        "items": items,
        "state": state,
    }


@router.post("/backups", response_model=BackupCreateOut)
async def create_backup(
    settings: Settings = Depends(get_app_config),
    runtimes=Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Take one copy now; the schedule keeps doing it on its own afterwards."""
    if settings.db_file is None or not settings.db_file.is_file():
        raise HTTPException(
            status.HTTP_400_BAD_REQUEST,
            "只有 SQLite 数据库支持自动备份；Postgres 请使用 pg_dump",
        )
    result = await runtimes.backup_once()
    if result is None:
        raise HTTPException(
            status.HTTP_500_INTERNAL_SERVER_ERROR,
            (getattr(runtimes, "backups", {}) or {}).get("last_error") or "备份失败",
        )
    return result


def _backup_path(settings: Settings, name: str) -> Path:
    """Resolve one stored copy, refusing anything the rotation did not write."""
    if not backup_store.NAME_RE.match(name or ""):
        raise HTTPException(status.HTTP_404_NOT_FOUND, "backup not found")
    path = backup_store.folder(settings) / name
    if not path.is_file():
        raise HTTPException(status.HTTP_404_NOT_FOUND, "backup not found")
    return path


@router.get("/backups/{name}")
async def download_stored_backup(
    name: str,
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    path = _backup_path(settings, name)
    return FileResponse(path, filename=name, media_type="application/octet-stream")


@router.delete("/backups/{name}", response_model=BackupDeleteOut)
async def delete_stored_backup(
    name: str,
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    _backup_path(settings, name)
    # The host storage policy is the single owner of retention and deletion.
    # The app may create and download copies but never removes a restore point
    # behind the operator's back.
    raise HTTPException(
        status.HTTP_409_CONFLICT,
        "备份由主机存储策略统一管理，应用内不提供删除",
    )
