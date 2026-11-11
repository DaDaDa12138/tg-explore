"""Folder synchronisation, source channels and joining channels."""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel
from sqlalchemy import select
from telethon.tl import functions, types

from app.api.deps import current_user, get_db, get_runtimes
from app.api.schemas import (
    BulkSourceOut,
    FolderOut,
    FolderSyncOut,
    HideUnreadableOut,
    OkOut,
    RawFoldersOut,
    SourceOut,
)
from app.db.models import Folder, Source
from app.db.session import Database
from app.telegram.folders import fetch_folders, resolve_folder_channels, sync_folder
from app.telegram.runtime import RuntimeManager
from app.utils import now, utc_iso

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api", tags=["folders"])


class SyncRequest(BaseModel):
    account_id: int


def _client(runtimes: RuntimeManager, account_id: int):
    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    return runtime.client


@router.post("/folders/sync", response_model=FolderSyncOut)
async def sync_folders(
    payload: SyncRequest,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    client = _client(runtimes, payload.account_id)
    infos = await fetch_folders(client)
    # Folder membership is resolved client-side (one dialog fetch for all folders).
    # The same fetch reports where each channel currently ends, so a new source can
    # start there instead of spending one history request per channel.
    tops: dict[int, int] = {}
    resolved = await resolve_folder_channels(client, infos, tops)
    summaries = []
    # One broken folder must not stop the others from syncing.
    for info in infos:
        try:
            async with db.write() as session:
                summaries.append(
                    await sync_folder(
                        session,
                        payload.account_id,
                        client,
                        info,
                        channels=resolved.get(info.folder_id, []),
                        tops=tops,
                    )
                )
        except Exception as exc:
            log.warning("folder %s (%s) sync failed: %s", info.folder_id, info.title, exc)
            summaries.append(
                {"folder_id": info.folder_id, "title": info.title, "error": str(exc)[:300], "channels": 0, "added": 0}
            )
    runtime = runtimes.get(payload.account_id)
    if runtime is not None:
        await runtime.reload_sources()
    return {"folders": summaries}


@router.get("/folders/raw", response_model=RawFoldersOut)
async def raw_folders(
    account_id: int,
    probe: bool = True,
    probe_ids: str = "",
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Diagnostics: the raw DialogFilter list plus whether getDialogs accepts each id."""
    client = _client(runtimes, account_id)
    result = await client(functions.messages.GetDialogFiltersRequest())
    items = getattr(result, "filters", result) or []
    rows = []
    for item in items:
        row = {
            "type": type(item).__name__,
            "id": getattr(item, "id", None),
            "title": _title_of(item),
            "peers": len(getattr(item, "include_peers", []) or []) + len(getattr(item, "pinned_peers", []) or []),
        }
        if probe and row["id"] is not None:
            try:
                dialogs = await client.get_dialogs(folder=int(row["id"]), limit=1)
                row["get_dialogs"] = f"ok ({len(dialogs)} shown)"
            except Exception as exc:
                row["get_dialogs"] = f"{type(exc).__name__}: {exc}"[:200]
        rows.append(row)
    probes = []
    for raw_id in [part.strip() for part in probe_ids.split(",") if part.strip()]:
        try:
            request = functions.messages.GetDialogsRequest(
                offset_date=None,
                offset_id=0,
                offset_peer=types.InputPeerEmpty(),
                limit=2,
                hash=0,
                folder_id=int(raw_id),
            )
            response = await client(request)
            probes.append({"folder_id": int(raw_id), "ok": True, "count": len(getattr(response, "dialogs", []))})
        except Exception as exc:
            probes.append({"folder_id": int(raw_id), "ok": False, "error": f"{type(exc).__name__}: {exc}"[:200]})
    return {"filters": rows, "probes": probes}


def _title_of(item) -> str:
    title = getattr(item, "title", None)
    return getattr(title, "text", title) or ""


@router.get("/folders", response_model=list[FolderOut])
async def list_folders(
    account_id: int,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    async with db.read() as session:
        folders = (
            await session.scalars(select(Folder).where(Folder.account_id == account_id).order_by(Folder.folder_id))
        ).all()
        return [
            {
                "id": folder.id,
                "folder_id": folder.folder_id,
                "kind": folder.kind,
                "title": folder.title,
                "emoticon": folder.emoticon,
                "peer_count": folder.peer_count,
                "synced_at": utc_iso(folder.synced_at),
                "channels": [
                    {
                        "id": source.id,
                        "channel_id": source.channel_id,
                        "title": source.title,
                        "username": source.username,
                        "kind": source.kind,
                        "is_member": source.is_member,
                        "can_read": source.can_read,
                        "noforwards": source.noforwards,
                        # A disabled source is still listed so the UI can offer to
                        # switch it back on, but nothing is enqueued for it.
                        "enabled": source.enabled,
                        # Telegram's age-gate flag; informational only, it does not
                        # mean the history is unreadable (125 of account 2's 148 read
                        # fine). `unreadable` is the probed truth.
                        "restricted": source.restricted,
                        "unreadable": source.unreadable,
                        # Telegram's own sentence about why it withholds the channel.
                        "block_reason": source.block_reason,
                        "last_msg_id": source.last_msg_id,
                        "head_msg_id": source.head_msg_id or 0,
                        "lag": max(0, (source.head_msg_id or 0) - (source.last_msg_id or 0)),
                        "last_synced_at": utc_iso(source.last_synced_at),
                        "last_error": source.last_error,
                    }
                    for source in folder.sources
                ],
            }
            for folder in folders
        ]


@router.get("/sources", response_model=list[SourceOut])
async def list_sources(
    account_id: int,
    folder_id: int | None = None,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    async with db.read() as session:
        if folder_id is not None:
            folder = await session.get(Folder, folder_id)
            # A folder id from another account must look like a missing folder, not
            # leak that account's channel list.
            if folder is None or folder.account_id != account_id:
                folder = None
            sources = list(folder.sources) if folder else []
        else:
            sources = list(
                (await session.scalars(select(Source).where(Source.account_id == account_id).order_by(Source.title))).all()
            )
        return [
            {
                "id": source.id,
                "channel_id": source.channel_id,
                "title": source.title,
                "username": source.username,
                "kind": source.kind,
                "is_member": source.is_member,
                "can_read": source.can_read,
                "noforwards": source.noforwards,
                # Telegram's age-gate flag; informational only, it does not mean the
                # history is unreadable.
                "restricted": source.restricted,
                # Probed: the channel answered a request for its newest message with
                # nothing, so the cursor and the lag mean nothing for it.
                "unreadable": source.unreadable,
                "block_reason": source.block_reason,
                "enabled": source.enabled,
                "last_msg_id": source.last_msg_id,
                "head_msg_id": source.head_msg_id or 0,
                # How many messages behind the channel the cursor is. Zero means the
                # source is caught up, which is the difference between "quiet" and
                # "stuck" that `last_synced_at` alone could not tell.
                "lag": max(0, (source.head_msg_id or 0) - (source.last_msg_id or 0)),
                "last_synced_at": utc_iso(source.last_synced_at),
                "last_error": source.last_error,
            }
            for source in sources
        ]


class BulkSourceRequest(BaseModel):
    """Switch a picked set of channels on or off in one request."""

    account_id: int
    ids: list[int]
    enabled: bool


class HideUnreadableRequest(BaseModel):
    account_id: int


@router.post("/sources/bulk", response_model=BulkSourceOut)
async def bulk_sources(
    payload: BulkSourceRequest,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Enable or disable many sources at once, scoped to their own account.

    The account check is part of the UPDATE: a source id belonging to another
    account is silently ignored instead of being reported, so the endpoint cannot be
    used to probe which ids exist.
    """
    if not payload.ids:
        return {"updated": 0}
    async with db.write() as session:
        rows = (
            await session.scalars(
                select(Source).where(Source.account_id == payload.account_id, Source.id.in_(payload.ids))
            )
        ).all()
        for source in rows:
            source.enabled = payload.enabled
        updated = len(rows)
    if updated:
        runtime = runtimes.get(payload.account_id)
        if runtime is not None:
            await runtime.reload_sources()
    return {"updated": updated}


@router.post("/sources/hide-unreadable", response_model=HideUnreadableOut)
async def hide_unreadable_sources(
    payload: HideUnreadableRequest,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Switch off every source Telegram refuses to serve.

    They are already skipped by the probe, so this saves no requests worth mentioning:
    it is about the list the user has to read. Nothing is deleted, and turning one back
    on simply puts it under the probe again -- it clears itself the moment it answers.
    """
    async with db.write() as session:
        rows = (
            await session.scalars(
                select(Source).where(Source.account_id == payload.account_id, Source.unreadable.is_(True))
            )
        ).all()
        for source in rows:
            source.enabled = False
        hidden = len(rows)
    runtime = runtimes.get(payload.account_id)
    if runtime is not None:
        await runtime.reload_sources()
    return {"hidden": hidden}


@router.post("/sources/{source_id}/join", response_model=OkOut)
async def join_source(
    source_id: int,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    async with db.read() as session:
        source = await session.get(Source, source_id)
        if source is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "source not found")
        account_id = source.account_id
        channel_id, access_hash = source.channel_id, source.access_hash
    client = _client(runtimes, account_id)
    try:
        await client(functions.channels.JoinChannelRequest(channel=types.InputChannel(channel_id, access_hash or 0)))
    except Exception as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"join failed: {exc}") from exc
    async with db.write() as session:
        source = await session.get(Source, source_id)
        source.is_member = True
        source.can_read = True
        source.last_error = None
        source.last_synced_at = now()
    runtime = runtimes.get(account_id)
    if runtime is not None:
        await runtime.reload_sources()
    return {"ok": True}
