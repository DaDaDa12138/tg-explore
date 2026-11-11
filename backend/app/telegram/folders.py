"""Folder (dialog filter) enumeration plus source/destination discovery."""
from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Any

from telethon import TelegramClient
from telethon.tl import functions, types

from app.db.models import Folder, FolderSource, Source
from app.db.queries import (
    select_folder,
    select_folder_source,
    select_folder_source_ids,
    select_source,
)
from app.utils import now

log = logging.getLogger(__name__)


@dataclass(slots=True)
class FolderInfo:
    folder_id: int
    kind: str
    title: str
    emoticon: str | None
    exclude_archived: bool


def _text(value: Any) -> str:
    return getattr(value, "text", None) or (str(value) if value is not None else "")


def restriction_reason(channel: Any) -> str | None:
    """Telegram's own sentence about why it withholds a channel.

    The dialog list already carries it, so this costs no request. It is what tells
    an age gate apart from "this channel was banned for breaking the rules" — the
    operator cannot tell those apart from the outside.
    """
    reasons = getattr(channel, "restriction_reason", None) or []
    texts = [getattr(item, "text", None) or getattr(item, "reason", None) for item in reasons]
    joined = "; ".join(text.strip() for text in texts if text and text.strip())
    return joined[:255] if joined else None


def _channel_of(entity: Any) -> types.Channel | types.ChannelForbidden | None:
    if isinstance(entity, (types.Channel, types.ChannelForbidden)):
        return entity
    return None


def can_post(channel: types.Channel) -> bool:
    """Whether this account may publish into the channel."""
    if getattr(channel, "left", False):
        return False
    if getattr(channel, "creator", False):
        return True
    rights = getattr(channel, "admin_rights", None)
    if rights is not None and getattr(rights, "post_messages", False):
        return True
    banned = getattr(channel, "banned_rights", None)
    if getattr(channel, "megagroup", False) and not (banned and getattr(banned, "send_messages", False)):
        return True
    return False


async def fetch_folders(client: TelegramClient) -> list[FolderInfo]:
    result = await client(functions.messages.GetDialogFiltersRequest())
    filters = getattr(result, "filters", result) or []
    folders: list[FolderInfo] = []
    for item in filters:
        if isinstance(item, types.DialogFilterChatlist):
            kind = "chatlist"
        elif isinstance(item, types.DialogFilter):
            kind = "filter"
        else:  # DialogFilterDefault or unknown
            continue
        folders.append(
            FolderInfo(
                folder_id=int(item.id),
                kind=kind,
                title=_text(item.title) or f"Folder {item.id}",
                emoticon=getattr(item, "emoticon", None),
                exclude_archived=bool(getattr(item, "exclude_archived", False)),
            )
        )
    return folders


async def _raw_filters(client: TelegramClient) -> list[Any]:
    result = await client(functions.messages.GetDialogFiltersRequest())
    return list(getattr(result, "filters", result) or [])


def _peer_id(peer: Any) -> int | None:
    for attr in ("channel_id", "chat_id", "user_id"):
        value = getattr(peer, attr, None)
        if value:
            return int(value)
    return None


def _peer_ids(peers: Any) -> set[int]:
    return {pid for pid in (_peer_id(peer) for peer in (peers or [])) if pid is not None}


def _muted(dialog: Any) -> bool:
    settings = getattr(getattr(dialog, "dialog", None), "notify_settings", None)
    until = getattr(settings, "mute_until", None)
    if not until:
        return False
    return until > now().replace(tzinfo=until.tzinfo) if until.tzinfo else until > now()


def _matches(item: Any, dialog: Any) -> bool:
    """Evaluate one DialogFilter against one dialog, the way clients render folders.

    Telegram rejects `messages.getDialogs(folder_id=N)` with FOLDER_ID_INVALID for
    some accounts (observed on a live account with two folders), so membership is
    computed client-side from the full dialog list instead.
    """
    entity = dialog.entity
    entity_id = getattr(entity, "id", None)
    if entity_id is None:
        return False
    if entity_id in _peer_ids(getattr(item, "exclude_peers", None)):
        return False
    explicit = _peer_ids(getattr(item, "include_peers", None)) | _peer_ids(getattr(item, "pinned_peers", None))
    if entity_id in explicit:
        return True
    if isinstance(item, types.DialogFilterChatlist):
        # Shared folders only ever contain the chats listed in include_peers.
        return False
    if getattr(item, "exclude_archived", False) and getattr(dialog, "archived", False):
        return False
    if getattr(item, "exclude_muted", False) and _muted(dialog):
        return False
    if getattr(item, "exclude_read", False) and not getattr(dialog, "unread_count", 0):
        return False
    if isinstance(entity, types.User):
        if getattr(entity, "bot", False) and getattr(item, "bots", False):
            return True
        if getattr(entity, "contact", False) and getattr(item, "contacts", False):
            return True
        return bool(getattr(item, "non_contacts", False))
    if isinstance(entity, types.Channel):
        if getattr(entity, "broadcast", False) and getattr(item, "broadcasts", False):
            return True
        if getattr(entity, "megagroup", False) and getattr(item, "groups", False):
            return True
        return False
    if isinstance(entity, types.Chat):
        return bool(getattr(item, "groups", False))
    return False


async def _all_dialogs(client: TelegramClient) -> list[Any]:
    """Every dialog of the account: the main list plus the archive."""
    dialogs: list[Any] = []
    seen: set[int] = set()
    for folder in (0, 1):
        try:
            async for dialog in client.iter_dialogs(folder=folder, limit=None):
                entity_id = getattr(dialog.entity, "id", None)
                if entity_id is None or entity_id in seen:
                    continue
                seen.add(entity_id)
                dialogs.append(dialog)
        except Exception as exc:
            log.warning("fetching dialogs for folder %s failed: %s", folder, exc)
    return dialogs


def _top_message(dialog: Any) -> int:
    """Id of the newest message the dialog list already told us about."""
    top = getattr(dialog.dialog, "top_message", None) or getattr(getattr(dialog, "message", None), "id", None)
    try:
        return int(top or 0)
    except (TypeError, ValueError):
        return 0


async def resolve_folder_channels(
    client: TelegramClient,
    infos: list[FolderInfo],
    tops: dict[int, int] | None = None,
) -> dict[int, list[types.Channel | types.ChannelForbidden]]:
    """Map every folder id to its channels, fetching the dialog list once.

    The optional tops dict is filled with channel id -> newest message id. The
    dialog list carries that number for free, which saves one history request per
    channel: a folder with 300 channels otherwise costs 300 round trips just to
    find out where "now" is, and Telegram answers that burst with a FloodWait.
    """
    if not infos:
        return {}
    filters = {int(getattr(item, "id", -1)): item for item in await _raw_filters(client)}
    dialogs = await _all_dialogs(client)
    result: dict[int, list[types.Channel | types.ChannelForbidden]] = {}
    for info in infos:
        item = filters.get(info.folder_id)
        if item is None:
            result[info.folder_id] = []
            continue
        channels: list[types.Channel | types.ChannelForbidden] = []
        seen: set[int] = set()
        for dialog in dialogs:
            if not _matches(item, dialog):
                continue
            entity = _channel_of(dialog.entity)
            if entity is None or entity.id in seen:
                continue
            seen.add(entity.id)
            channels.append(entity)
            if tops is not None:
                top = _top_message(dialog)
                if top:
                    tops[entity.id] = top
        # Chats listed in a shared folder that we have not joined yet.
        extra = [peer for peer in (getattr(item, "include_peers", None) or []) if _peer_id(peer) not in seen]
        if extra and isinstance(item, types.DialogFilterChatlist):
            try:
                found = await client(functions.channels.GetChannelsRequest(id=extra[:100]))
                for entity in found.chats:
                    channel = _channel_of(entity)
                    if channel is not None and channel.id not in seen:
                        seen.add(channel.id)
                        channels.append(channel)
            except Exception as exc:
                log.debug("resolving unjoined chatlist peers failed: %s", exc)
        result[info.folder_id] = channels
    return result


async def iter_folder_channels(client: TelegramClient, folder_id: int) -> list[types.Channel | types.ChannelForbidden]:
    info = FolderInfo(folder_id=folder_id, kind="filter", title=str(folder_id), emoticon=None, exclude_archived=False)
    return (await resolve_folder_channels(client, [info])).get(folder_id, [])


async def sync_folder(
    session,
    account_id: int,
    client: TelegramClient,
    info: FolderInfo,
    channels: list[types.Channel | types.ChannelForbidden] | None = None,
    tops: dict[int, int] | None = None,
) -> dict[str, Any]:
    """Persist one folder and its channels; returns a summary dict.

    The optional tops dict (channel id -> newest message id) lets a brand-new
    source start at "now" without a history request of its own.
    """
    folder = await session.scalar(
        select_folder(account_id, info.folder_id)
    )
    if folder is None:
        folder = Folder(account_id=account_id, folder_id=info.folder_id, kind=info.kind)
        session.add(folder)
        await session.flush()

    folder.kind = info.kind
    folder.title = info.title
    folder.emoticon = info.emoticon
    folder.exclude_archived = info.exclude_archived
    folder.synced_at = now()

    if channels is None:
        channels = await iter_folder_channels(client, info.folder_id)
    keep: list[int] = []
    added = 0
    baselined = 0
    for channel in channels:
        source = await session.scalar(
            select_source(account_id, channel.id)
        )
        if source is None:
            source = Source(account_id=account_id, channel_id=channel.id)
            session.add(source)
            await session.flush()
            added += 1
        top = (tops or {}).get(channel.id, 0)
        if top:
            # The dialog list already carries the newest message id, so the backlog
            # costs nothing to know. Never let it move backwards: a stale dialog
            # must not make a source look caught up.
            source.head_msg_id = max(source.head_msg_id or 0, top)
            if not source.baselined:
                # Same starting point the catch-up loop would compute, one request cheaper.
                source.last_msg_id = top
                source.baselined = True
                baselined += 1
        source.access_hash = getattr(channel, "access_hash", None)
        source.title = getattr(channel, "title", None) or str(channel.id)
        source.username = getattr(channel, "username", None)
        source.kind = "broadcast" if getattr(channel, "broadcast", False) else ("group" if getattr(channel, "megagroup", False) else "channel")
        source.is_member = not getattr(channel, "left", False) and not isinstance(channel, types.ChannelForbidden)
        source.noforwards = bool(getattr(channel, "noforwards", False))
        source.can_read = source.is_member
        # Free from the dialog entity: no extra request needed to learn that the
        # account cannot see this channel's messages yet.
        source.restricted = bool(getattr(channel, "restricted", False))
        source.block_reason = restriction_reason(channel)
        keep.append(source.id)

        link = await session.scalar(select_folder_source(folder.id, source.id))
        if link is None:
            session.add(FolderSource(folder_id=folder.id, source_id=source.id))

    # Drop links for channels that left the folder.
    rows = (await session.execute(select_folder_source_ids(folder.id))).all()
    for link_id, source_id in rows:
        if source_id not in keep:
            link = await session.get(FolderSource, link_id)
            if link is not None:
                await session.delete(link)

    folder.peer_count = len(keep)
    await session.flush()
    return {
        "folder_id": info.folder_id,
        "title": info.title,
        "channels": len(keep),
        "added": added,
        "baselined": baselined,
    }
