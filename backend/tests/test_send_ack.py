"""Send acknowledgement must be tied to random_id, peer and document."""
from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.telegram.send_ack import SendAckUnknownError, message_from_send_response
from telethon.tl import types


def _message(**overrides):
    values = dict(
        id=777,
        message="caption",
        peer_id=types.PeerChannel(456),
        document=SimpleNamespace(id=9, size=123),
    )
    values.update(overrides)
    return SimpleNamespace(**values)


def _response(*, random_id=42, message=None, extra=(), result_cls=SimpleNamespace):
    updates = [types.UpdateMessageID(random_id=random_id, id=777), *extra]
    if message is not None:
        updates.append(types.UpdateNewChannelMessage(message=message, pts=1, pts_count=1))
    return result_cls(updates=updates)


def test_ack_requires_matching_message_id_peer_document_and_caption():
    message = _message()
    found = message_from_send_response(
        _response(message=message),
        dst=SimpleNamespace(channel_id=456),
        random_id=42,
        caption="caption",
        expected_size=123,
    )
    assert found is message


@pytest.mark.parametrize(
    "response",
    [
        SimpleNamespace(updates=[]),
        SimpleNamespace(updates=[types.UpdateMessageID(random_id=99, id=777)]),
        SimpleNamespace(updates=[types.UpdateMessageID(random_id=42, id=777)]),  # no message
        SimpleNamespace(
            updates=[
                types.UpdateMessageID(random_id=42, id=777),
                types.UpdateMessageID(random_id=42, id=778),
            ]
        ),
    ],
)
def test_ambiguous_or_missing_mapping_is_unknown(response):
    with pytest.raises(SendAckUnknownError):
        message_from_send_response(
            response,
            dst=SimpleNamespace(channel_id=456),
            random_id=42,
            caption="caption",
            expected_size=123,
        )


@pytest.mark.parametrize(
    "bad",
    [
        _message(peer_id=types.PeerUser(456)),
        _message(peer_id=types.PeerChannel(457)),
        _message(document=SimpleNamespace(id=9, size=124)),
        _message(message="other"),
    ],
)
def test_wrong_peer_size_or_caption_is_not_success(bad):
    with pytest.raises(SendAckUnknownError):
        message_from_send_response(
            _response(message=bad),
            dst=SimpleNamespace(channel_id=456),
            random_id=42,
            caption="caption",
            expected_size=123,
        )


def test_multiple_matching_messages_are_rejected():
    message = _message()
    response = _response(
        message=message,
        extra=[types.UpdateNewChannelMessage(message=message, pts=2, pts_count=1)],
    )
    with pytest.raises(SendAckUnknownError):
        message_from_send_response(
            response,
            dst=SimpleNamespace(channel_id=456),
            random_id=42,
            caption="caption",
            expected_size=123,
        )
