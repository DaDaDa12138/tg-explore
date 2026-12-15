"""A request Telegram never answers must not wait forever."""
from __future__ import annotations

import asyncio
from types import SimpleNamespace

import pytest
from app.telegram.client import PacedClient, build_client
from telethon import TelegramClient
from telethon.sessions import StringSession


def _sender() -> SimpleNamespace:
    calls: list[BaseException] = []

    def start_reconnect(error: BaseException) -> None:
        calls.append(error)

    sender = SimpleNamespace(_start_reconnect=start_reconnect, rebuilds=calls)
    return sender


def _client(deadline: float = 0.05) -> PacedClient:
    client = PacedClient(StringSession(), 1, "hash")
    client.request_deadline = deadline
    return client


async def test_a_request_that_is_never_answered_is_abandoned(monkeypatch):
    """The 21:21 stall: the socket stayed up and the answer never came."""
    seen: list[float] = []

    async def never_answers(self, sender, request, ordered=False, flood_sleep_threshold=None):
        seen.append(asyncio.get_running_loop().time())
        await asyncio.Event().wait()

    monkeypatch.setattr(TelegramClient, "_call", never_answers)
    client = _client()
    sender = _sender()

    with pytest.raises(TimeoutError):
        await client._call(sender, object())

    assert len(sender.rebuilds) == 1, "a silent request must ask for a new session"
    assert seen, "the request was actually attempted"


async def test_the_abandoned_request_says_why(monkeypatch):
    """A bare TimeoutError logs as an empty message; say what happened instead."""

    async def never_answers(self, sender, request, ordered=False, flood_sleep_threshold=None):
        await asyncio.Event().wait()

    monkeypatch.setattr(TelegramClient, "_call", never_answers)
    client = _client(deadline=0.05)
    sender = _sender()

    with pytest.raises(TimeoutError) as caught:
        await client._call(sender, object())

    assert "no answer from Telegram" in str(caught.value)


async def test_one_rebuild_covers_every_request_that_timed_out(monkeypatch):
    """Sixteen streams notice the same silence at the same moment."""

    async def never_answers(self, sender, request, ordered=False, flood_sleep_threshold=None):
        await asyncio.Event().wait()

    monkeypatch.setattr(TelegramClient, "_call", never_answers)
    client = _client()
    sender = _sender()

    results = await asyncio.gather(
        *(client._call(sender, object()) for _ in range(16)), return_exceptions=True
    )

    assert all(isinstance(item, TimeoutError) for item in results)
    assert len(sender.rebuilds) == 1, "one rebuild, not sixteen"


async def test_an_answered_request_comes_back_untouched(monkeypatch):
    async def answers(self, sender, request, ordered=False, flood_sleep_threshold=None):
        return ("ok", ordered)

    monkeypatch.setattr(TelegramClient, "_call", answers)
    client = _client()
    sender = _sender()

    assert await client._call(sender, object(), ordered=True) == ("ok", True)
    assert sender.rebuilds == []


def test_the_account_client_carries_the_deadline():
    client = build_client(api_id=1, api_hash="hash")

    assert isinstance(client, PacedClient)
    assert client.request_deadline > 0


def test_build_client_disables_telethon_catch_up_by_default():
    """Telethon's catch-up has no throttle; the runtime paces it instead."""
    client = build_client(api_id=1, api_hash="hash")

    assert client._catch_up is False


def test_build_client_honours_explicit_catch_up():
    client = build_client(api_id=1, api_hash="hash", catch_up=True)

    assert client._catch_up is True


async def test_a_slow_history_page_does_not_rebuild_the_session(monkeypatch):
    """Rebuilding on a read re-arms the channel-difference loop (Telethon #4142)."""
    from app.telegram import client as client_module
    from telethon.tl import types
    from telethon.tl.functions.messages import GetHistoryRequest

    async def never_answers(self, sender, request, ordered=False, flood_sleep_threshold=None):
        await asyncio.Event().wait()

    monkeypatch.setattr(TelegramClient, "_call", never_answers)
    monkeypatch.setattr(client_module, "READ_DEADLINE", 0.05)
    client = _client()
    sender = _sender()
    request = GetHistoryRequest(
        peer=types.InputPeerChannel(channel_id=1, access_hash=0),
        offset_id=0,
        offset_date=None,
        add_offset=0,
        limit=10,
        max_id=0,
        min_id=0,
        hash=0,
    )

    with pytest.raises(TimeoutError):
        await client._call(sender, request)

    assert sender.rebuilds == [], "a read timeout must not rebuild the session"


async def test_a_channel_difference_sleeps_through_flood_wait(monkeypatch):
    """The update loop needs its own threshold, or it retries the same pts for ever."""
    from telethon.tl.functions.updates import GetChannelDifferenceRequest
    from telethon.tl.types import ChannelMessagesFilterEmpty, InputChannel

    seen: list[int | None] = []

    async def answers(self, sender, request, ordered=False, flood_sleep_threshold=None):
        seen.append(flood_sleep_threshold)
        return "ok"

    monkeypatch.setattr(TelegramClient, "_call", answers)
    client = _client()
    sender = _sender()
    request = GetChannelDifferenceRequest(
        channel=InputChannel(channel_id=1, access_hash=0),
        filter=ChannelMessagesFilterEmpty(),
        pts=1,
        limit=100,
    )

    assert await client._call(sender, request) == "ok"
    assert seen == [60]
    assert sender.rebuilds == []


async def test_exported_sender_is_disconnected_when_export_auth_fails(monkeypatch):
    """F038-09: a failed ExportAuthorization must not leak pending sender loops."""
    from app.telegram import client as client_module

    made = []

    class FakeSender:
        def __init__(self, *args, **kwargs):
            self.disconnected = False
            made.append(self)

        async def connect(self, connection):
            return None

        async def send(self, request):
            return None

        async def disconnect(self):
            self.disconnected = True

    class FailingClient(PacedClient):
        async def _get_dc(self, dc_id):
            return SimpleNamespace(ip_address="127.0.0.1", port=443, id=dc_id)

        def _connection(self, *args, **kwargs):
            return object()

        async def __call__(self, request, *args, **kwargs):
            raise RuntimeError("ExportAuthorizationRequest failed")

    monkeypatch.setattr(client_module, "MTProtoSender", FakeSender)
    client = FailingClient(StringSession(), 1, "hash")

    with pytest.raises(RuntimeError, match="ExportAuthorizationRequest failed"):
        await client._create_exported_sender(2)

    assert made and made[0].disconnected, "the half-built sender must be closed"
