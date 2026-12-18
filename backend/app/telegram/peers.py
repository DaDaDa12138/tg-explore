"""Typed Telegram peer identity helpers.

The database stores the raw channel id (the number in ``PeerChannel``), while
Telethon exposes ``Message.chat_id`` as a marked id (``-100...``).  Comparing
those two values directly reports a mismatch for every real channel.  Keep the
conversion in one place, accept only channel peers, and never use ``abs`` to
guess what a negative number meant.
"""
from __future__ import annotations

from telethon import types, utils

MARKED_CHANNEL_BASE = 1_000_000_000_000


class PeerIdentityError(ValueError):
    """A peer is not a channel or has no usable identity."""


def raw_channel_id(value: object) -> int:
    """Return the raw channel id from a PeerChannel or raw positive int.

    Marked ids are intentionally rejected here; callers holding a value read
    from Telegram must use :func:`canonical_channel_id`, which validates the
    PeerChannel type instead of guessing from the sign.
    """
    if isinstance(value, types.PeerChannel):
        channel = int(value.channel_id or 0)
        if channel > 0:
            return channel
    if isinstance(value, (types.PeerUser, types.PeerChat)):
        raise PeerIdentityError("peer is not a channel")
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        raise PeerIdentityError(f"not a raw channel id: {value!r}")
    return int(value)


def canonical_channel_id(value: object) -> int:
    """Normalise a raw or marked channel id to the raw database form.

    ``utils.resolve_id`` is used for marked values so a negative user/chat id
    cannot accidentally be reinterpreted as a channel by arithmetic.
    """
    if value is None or value == 0:
        return 0
    if isinstance(value, types.PeerChannel):
        return raw_channel_id(value)
    if isinstance(value, (types.PeerUser, types.PeerChat)):
        raise PeerIdentityError("peer is not a channel")
    if isinstance(value, bool) or not isinstance(value, int):
        raise PeerIdentityError(f"invalid channel id: {value!r}")
    if value > 0:
        return int(value)
    resolved, peer_type = utils.resolve_id(int(value))
    if peer_type is not types.PeerChannel:
        raise PeerIdentityError(f"not a marked channel id: {value!r}")
    return raw_channel_id(types.PeerChannel(int(resolved)))


def marked_channel_id(channel_id: int) -> int:
    """Return Telethon's marked id for a raw channel id (for tests/diagnostics)."""
    return -MARKED_CHANNEL_BASE - raw_channel_id(channel_id)


def message_channel_id(message: object) -> int:
    """Extract the raw channel id from a Telethon message without guessing.

    ``peer_id`` is authoritative.  If it is missing (legacy/minimal objects),
    ``chat_id`` is accepted only when it resolves to a PeerChannel.  Users,
    groups, missing peers and malformed marked ids raise PeerIdentityError.
    """
    peer = getattr(message, "peer_id", None)
    if peer is not None:
        if isinstance(peer, types.PeerChannel):
            return raw_channel_id(peer)
        if isinstance(peer, (types.PeerUser, types.PeerChat)):
            raise PeerIdentityError("message peer is not a channel")
        # Some fixture/legacy objects expose only a channel_id attribute.
        channel = getattr(peer, "channel_id", None)
        if channel:
            return raw_channel_id(int(channel))
        raise PeerIdentityError("message peer has no channel identity")
    chat_id = getattr(message, "chat_id", None)
    if chat_id is None:
        raise PeerIdentityError("message has no peer identity")
    return canonical_channel_id(int(chat_id))


def message_matches_channel(message: object, expected_channel_id: int) -> bool:
    """True only when the message's channel is known and equals the expected raw id."""
    try:
        expected = raw_channel_id(int(expected_channel_id))
    except (PeerIdentityError, TypeError, ValueError):
        return False
    try:
        actual = message_channel_id(message)
    except (PeerIdentityError, TypeError, ValueError):
        return False
    return actual == expected
