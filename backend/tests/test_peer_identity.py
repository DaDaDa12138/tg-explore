"""Typed raw/marked Telegram channel identity regression tests."""
from __future__ import annotations

import pytest
from app.telegram import peers
from telethon.tl import types


def test_real_telethon_channel_message_uses_marked_chat_id_but_raw_identity():
    message = types.Message(id=7, peer_id=types.PeerChannel(456))
    assert message.chat_id == -1000000000456
    assert peers.message_channel_id(message) == 456
    assert peers.canonical_channel_id(message.chat_id) == 456
    assert peers.marked_channel_id(456) == -1000000000456
    assert peers.message_matches_channel(message, 456)
    assert not peers.message_matches_channel(message, 457)


@pytest.mark.parametrize(
    "peer",
    [types.PeerUser(456), types.PeerChat(456), types.PeerChannel(0)],
)
def test_non_channel_or_empty_peer_is_rejected(peer):
    message = types.Message(id=1, peer_id=peer)
    with pytest.raises(peers.PeerIdentityError):
        peers.message_channel_id(message)
    with pytest.raises(peers.PeerIdentityError):
        peers.raw_channel_id(peer)


def test_marked_user_id_not_guessed_as_channel():
    with pytest.raises(peers.PeerIdentityError):
        peers.canonical_channel_id(-456)
    with pytest.raises(peers.PeerIdentityError):
        peers.canonical_channel_id(-1)
    assert not peers.message_matches_channel(
        types.Message(id=1, peer_id=types.PeerUser(99)), 456
    )
