"""Proof that one SendMediaRequest created the intended message.

Telegram returns an Updates/UpdatesCombined container.  A message object inside
it is not enough: it must be linked to the durable random_id (UpdateMessageID),
belong to the destination channel, and match the document we uploaded.  If the
container is truncated or contains no unambiguous mapping, the outcome is
unknown and the caller must reconcile with the same random_id.
"""
from __future__ import annotations

from telethon.tl import types

from app.telegram.peers import canonical_channel_id, message_matches_channel


class SendAckUnknownError(RuntimeError):
    """The server response cannot prove this random_id created the message."""


def _message_caption(message: object) -> str:
    # A caption is exposed as .message on Telethon Message; fixtures sometimes
    # provide .caption/.text instead.
    for name in ("message", "caption", "text"):
        value = getattr(message, name, None)
        if value is not None:
            return str(value)
    return ""


def message_from_send_response(
    result: object,
    *,
    dst: object,
    random_id: int,
    caption: str | None = None,
    expected_size: int | None = None,
) -> object:
    updates = list(getattr(result, "updates", ()) or ())
    if not updates:
        # e.g. UpdatesTooLong has no mapping and cannot confirm this send.
        raise SendAckUnknownError("send response contains no updates")
    mappings: list[int] = []
    messages: list[object] = []
    for update in updates:
        if isinstance(update, types.UpdateMessageID):
            try:
                if int(update.random_id) == int(random_id):
                    mappings.append(int(update.id))
            except (TypeError, ValueError):
                continue
        message = getattr(update, "message", None)
        if message is not None:
            messages.append(message)
    mapping_ids = set(mappings)
    if len(mapping_ids) != 1:
        raise SendAckUnknownError("send response has no unambiguous UpdateMessageID")
    expected_id = next(iter(mapping_ids))
    if expected_id <= 0:
        raise SendAckUnknownError("UpdateMessageID has an invalid message id")
    # The destination must be a channel whose identity we can prove.  A
    # missing/foreign peer is not evidence that the message belongs here.
    try:
        if hasattr(dst, "channel_id") and getattr(dst, "channel_id", None):
            expected_channel = canonical_channel_id(int(dst.channel_id))
        else:
            expected_channel = canonical_channel_id(dst)
    except (TypeError, ValueError, AttributeError) as exc:
        raise SendAckUnknownError("send destination has no channel identity") from exc
    if not expected_channel:
        raise SendAckUnknownError("send destination has no channel identity")
    matched: list[object] = []
    for message in messages:
        if int(getattr(message, "id", 0) or 0) != expected_id:
            continue
        if not message_matches_channel(message, expected_channel):
            continue
        document = getattr(message, "document", None)
        if document is None:
            continue
        if expected_size is not None and int(getattr(document, "size", 0) or 0) != int(expected_size):
            continue
        if caption is not None and _message_caption(message) != caption:
            continue
        matched.append(message)
    if len(matched) != 1:
        raise SendAckUnknownError(
            f"send response has no unique message matching id={expected_id}, destination and content"
        )
    return matched[0]
