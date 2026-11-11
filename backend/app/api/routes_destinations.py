"""Destination channels: discovery, creation and registration."""
from __future__ import annotations

from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from telethon import errors
from telethon.tl import functions, types

from app.api.deps import current_user, get_db, get_runtimes
from app.api.schemas import (
    DestinationAddOut,
    DestinationAuditOut,
    DestinationCandidateOut,
    DestinationCreateOut,
    DestinationOut,
    DestinationSyncOut,
    OkOut,
    TestMessageOut,
)
from app.db.models import D_SENDING, D_SENT, Delivery, Destination, Route
from app.db.session import Database
from app.telegram import reconcile
from app.telegram.errors import classify
from app.telegram.folders import can_post
from app.telegram.runtime import RuntimeManager
from app.utils import now, utc_iso

router = APIRouter(prefix="/api/destinations", tags=["destinations"])


class AddRequest(BaseModel):
    account_id: int
    channel_id: int


class CreateRequest(BaseModel):
    account_id: int
    title: str = Field(min_length=1, max_length=128)
    about: str = ""


def _client(runtimes: RuntimeManager, account_id: int):
    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    return runtime.client


@router.get("", response_model=list[DestinationOut])
async def list_destinations(
    account_id: int,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    since = now() - timedelta(hours=24)
    async with db.read() as session:
        rows = (
            await session.scalars(
                select(Destination)
                .where(Destination.account_id == account_id, Destination.dismissed.is_(False))
                .order_by(Destination.title)
            )
        ).all()
        # One row per destination: how many rules point here and how busy it is.
        # Every aggregate is scoped to this account: two accounts can post into the
        # same channel, and a shared channel id would otherwise mix their numbers.
        rule_counts = {
            destination_id: count
            for destination_id, count in (
                await session.execute(
                    select(Route.destination_id, func.count(Route.id))
                    .where(Route.account_id == account_id)
                    .group_by(Route.destination_id)
                )
            ).all()
        }
        recent = {
            channel_id: count
            for channel_id, count in (
                await session.execute(
                    select(Delivery.dst_channel_id, func.count(Delivery.id))
                    .join(Route, Route.id == Delivery.route_id)
                    .where(
                        Route.account_id == account_id,
                        Delivery.status == D_SENT,
                        Delivery.sent_at >= since,
                    )
                    .group_by(Delivery.dst_channel_id)
                )
            ).all()
        }
        latest = dict(
            (
                await session.execute(
                    select(Delivery.dst_channel_id, func.max(Delivery.sent_at))
                    .join(Route, Route.id == Delivery.route_id)
                    .where(Route.account_id == account_id, Delivery.status == D_SENT)
                    .group_by(Delivery.dst_channel_id)
                )
            ).all()
        )
        return [
            {
                "id": row.id,
                "channel_id": row.channel_id,
                "title": row.title,
                "username": row.username,
                "can_post": row.can_post,
                "slowmode_seconds": row.slowmode_seconds,
                "last_synced_at": utc_iso(row.last_synced_at),
                "last_error": row.last_error,
                "last_audit_at": utc_iso(row.last_audit_at),
                "audit": row.audit_json,
                "stats": {
                    "routes": rule_counts.get(row.id, 0),
                    "sent_24h": recent.get(row.channel_id, 0),
                    "last_sent_at": utc_iso(latest.get(row.channel_id)),
                },
            }
            for row in rows
        ]


@router.get("/candidates", response_model=list[DestinationCandidateOut])
async def candidates(
    account_id: int,
    runtimes: RuntimeManager = Depends(get_runtimes),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    client = _client(runtimes, account_id)
    async with db.read() as session:
        # Channels the user removed stay selectable here: adding one back clears the flag.
        known = set(
            (
                await session.scalars(
                    select(Destination.channel_id).where(
                        Destination.account_id == account_id, Destination.dismissed.is_(False)
                    )
                )
            ).all()
        )
    result = []
    async for dialog in client.iter_dialogs(limit=None):
        entity = dialog.entity
        if not isinstance(entity, types.Channel) or entity.id in known:
            continue
        if not can_post(entity):
            continue
        result.append(
            {
                "channel_id": entity.id,
                "title": entity.title,
                "username": entity.username,
                "broadcast": bool(entity.broadcast),
                "megagroup": bool(entity.megagroup),
                "participants": getattr(entity, "participants_count", None),
            }
        )
    result.sort(key=lambda item: item["title"].lower())
    return result


async def _upsert(db: Database, account_id: int, channel) -> Destination:
    async with db.write() as session:
        row = await session.scalar(
            select(Destination).where(
                Destination.account_id == account_id, Destination.channel_id == channel.id
            )
        )
        if row is None:
            row = Destination(account_id=account_id, channel_id=channel.id)
            session.add(row)
        row.access_hash = getattr(channel, "access_hash", None)
        row.title = getattr(channel, "title", None) or str(channel.id)
        row.username = getattr(channel, "username", None)
        row.can_post = can_post(channel) if isinstance(channel, types.Channel) else False
        slowmode = getattr(channel, "slowmode_seconds", None)
        row.slowmode_seconds = int(slowmode or 0)
        row.dismissed = False
        row.last_synced_at = now()
        row.last_error = None
        await session.flush()
        session.expunge(row)
        return row


@router.post("", response_model=DestinationAddOut)
async def add_destination(
    payload: AddRequest,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    client = _client(runtimes, payload.account_id)
    try:
        channel = await client.get_entity(types.PeerChannel(payload.channel_id))
        full = await client(functions.channels.GetFullChannelRequest(channel=channel))
        channel.slowmode_seconds = getattr(full.full_chat, "slowmode_seconds", 0)
    except Exception as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"cannot read channel: {exc}") from exc
    row = await _upsert(db, payload.account_id, channel)
    return {"id": row.id, "title": row.title, "can_post": row.can_post, "slowmode_seconds": row.slowmode_seconds}


@router.post("/create", response_model=DestinationCreateOut)
async def create_destination(
    payload: CreateRequest,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    client = _client(runtimes, payload.account_id)
    try:
        updates = await client(
            functions.channels.CreateChannelRequest(title=payload.title, about=payload.about, megagroup=False)
        )
        channel = next((chat for chat in updates.chats if isinstance(chat, types.Channel)), None)
        if channel is None:
            raise RuntimeError("Telegram returned no channel")
    except Exception as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"cannot create channel: {exc}") from exc
    row = await _upsert(db, payload.account_id, channel)
    return {"id": row.id, "title": row.title, "channel_id": row.channel_id, "can_post": row.can_post}


@router.post("/sync", response_model=DestinationSyncOut)
async def sync_destinations(
    account_id: int,
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Force a rescan now; the runtime also does this on a timer."""
    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    return await runtime.sync_destinations()


@router.post("/{destination_id}/audit", response_model=DestinationAuditOut)
async def audit_destination(
    destination_id: int,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Read the channel back now and compare it with the delivery ledger."""
    async with db.read() as session:
        row = await session.get(Destination, destination_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "destination not found")
        account_id = row.account_id
        channel_id = int(row.channel_id)
        title = row.title
        previous = dict(row.audit_json or {})
        # Message ids reach the row when a part settles, so a channel that is being
        # written to right now holds messages the ledger cannot know about yet.
        busy = (
            await session.scalar(
                select(Delivery.id)
                .where(Delivery.status == D_SENDING, Delivery.dst_channel_id == channel_id)
                .limit(1)
            )
        ) is not None
    client = _client(runtimes, account_id)
    try:
        result = await reconcile.audit(client, db, channel_id, previous, busy=busy)
    except errors.FloodError as exc:
        raise HTTPException(
            status.HTTP_429_TOO_MANY_REQUESTS, f"Telegram asks to wait {int(exc.seconds)}s"
        ) from exc
    except errors.RPCError as exc:
        raise HTTPException(status.HTTP_502_BAD_GATEWAY, classify(exc).message) from exc
    async with db.write() as session:
        row = await session.get(Destination, destination_id)
        if row is not None:
            row.audit_json = result
            row.last_audit_at = now()
    reconcile.note(destination_id, title, result)
    return result


@router.post("/{destination_id}/test", response_model=TestMessageOut)
async def test_destination(
    destination_id: int,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Send one harmless message so the operator knows posting really works."""
    async with db.read() as session:
        row = await session.get(Destination, destination_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "destination not found")
        account_id = row.account_id
        channel_id = row.channel_id
        access_hash = row.access_hash
        title = row.title or str(channel_id)
    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "账号未连接，请先在账号页重新连接")
    client = runtime.client
    if access_hash is None:
        try:
            peer = await client.get_entity(types.PeerChannel(channel_id))
        except Exception as exc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, f"无法读取频道：{exc}") from exc
    else:
        peer = types.InputPeerChannel(channel_id=channel_id, access_hash=access_hash)
    await runtime.limiter.acquire(channel_id)
    text = f"✅ tg-copy 测试消息\n\n频道「{title}」可以正常接收转发内容。"
    try:
        message = await client.send_message(peer, text)
    except Exception as exc:
        error = classify(exc)
        async with db.write() as session:
            row = await session.get(Destination, destination_id)
            if row is not None:
                row.last_error = f"{error.code}: {error.message}"
        raise HTTPException(status.HTTP_400_BAD_REQUEST, f"发送失败：{error.message}") from exc
    async with db.write() as session:
        row = await session.get(Destination, destination_id)
        if row is not None:
            row.last_error = None
    return {"ok": True, "message_id": message.id}


@router.delete("/{destination_id}", response_model=OkOut)
async def delete_destination(
    destination_id: int,
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    async with db.write() as session:
        row = await session.get(Destination, destination_id)
        if row is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "destination not found")
        in_use = await session.scalar(
            select(func.count(Route.id)).where(Route.destination_id == destination_id)
        )
        if in_use:
            raise HTTPException(
                status.HTTP_409_CONFLICT,
                f"该目标频道还有 {in_use} 条转发规则，请先删除规则",
            )
        # Soft delete: the periodic sync would otherwise re-register the channel
        # within minutes, which looks like the delete button does nothing.
        row.dismissed = True
        row.can_post = False
    return {"ok": True}
