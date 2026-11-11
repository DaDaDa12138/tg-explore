"""Diagnostics must answer with an HTTP error, not an ASGI traceback."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.api import routes_debug
from fastapi import HTTPException
from telethon import errors


async def test_a_flood_wait_becomes_a_429_with_the_wait():
    async def boom():
        raise errors.FloodWaitError(request=None, capture=7)

    with pytest.raises(HTTPException) as caught:
        await routes_debug._telegram_errors(boom)()

    assert caught.value.status_code == 429
    assert "7" in caught.value.detail


async def test_a_non_premium_flood_is_answered_too():
    async def boom():
        raise errors.FloodPremiumWaitError(request=None, capture=3)

    with pytest.raises(HTTPException) as caught:
        await routes_debug._telegram_errors(boom)()

    assert caught.value.status_code == 429
    assert "3" in caught.value.detail


async def test_other_telegram_errors_become_a_502():
    async def boom():
        raise errors.ChannelPrivateError(request=None)

    with pytest.raises(HTTPException) as caught:
        await routes_debug._telegram_errors(boom)()

    assert caught.value.status_code == 502
    assert "ChannelPrivateError" in caught.value.detail


async def test_http_errors_pass_through_untouched():
    async def boom():
        raise HTTPException(409, "account is not connected")

    with pytest.raises(HTTPException) as caught:
        await routes_debug._telegram_errors(boom)()

    assert caught.value.status_code == 409
    assert caught.value.detail == "account is not connected"


async def test_a_working_call_is_returned_unchanged():
    async def ok():
        return {"messages": []}

    assert await routes_debug._telegram_errors(ok)() == {"messages": []}


class _FloodingClient:
    def is_connected(self) -> bool:
        return True

    async def get_entity(self, peer):
        raise errors.FloodWaitError(request=None, capture=11)


def test_the_endpoint_itself_answers_429(client, admin, monkeypatch):
    runtime = SimpleNamespace(client=_FloodingClient())
    monkeypatch.setattr(client.app.state.runtimes, "get", lambda account_id: runtime)

    response = client.get("/api/debug/channel", params={"account_id": 1, "channel_id": 111})

    assert response.status_code == 429, response.text
    assert "11" in response.json()["detail"]


def test_the_speed_probe_needs_a_connected_account(client, admin, monkeypatch):
    runtime = SimpleNamespace(client=None, sender=None)
    monkeypatch.setattr(client.app.state.runtimes, "get", lambda account_id: runtime)

    response = client.get("/api/debug/speed", params={"account_id": 1, "channel_id": 111, "msg_id": 5})

    assert response.status_code == 409, response.text


class _FileClient:
    def is_connected(self) -> bool:
        return True

    async def get_entity(self, peer):
        return SimpleNamespace(id=111)

    async def get_messages(self, entity, ids=None, limit=None):
        document = SimpleNamespace(size=4 * 1024 * 1024)
        return SimpleNamespace(id=5, media=SimpleNamespace(), document=document, photo=None)


class _CountingSender:
    def __init__(self) -> None:
        self.download_pacer = SimpleNamespace(rate=12.0)
        self.calls = 0

    async def _chunk(self, message, offset, length):
        self.calls += 1
        return b"z" * length


def test_the_speed_probe_reports_what_the_account_got(client, admin, monkeypatch):
    sender = _CountingSender()
    runtime = SimpleNamespace(client=_FileClient(), sender=sender)
    monkeypatch.setattr(client.app.state.runtimes, "get", lambda account_id: runtime)

    response = client.get(
        "/api/debug/speed",
        params={"account_id": 1, "channel_id": 111, "msg_id": 5, "streams": 4, "depth": 2, "seconds": 1},
    )

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["workers"] == 8
    assert body["depth"] == 2
    assert body["requests"] > 0
    assert body["mbps"] > 0
    assert body["pacer_before"] == 12.0


async def test_catchup_state_survives_sources_with_the_same_lag():
    """Sorting by (lag, source) blew up when two channels sat at the same lag."""
    from app.telegram.runtime import SourceRef

    sources = {
        1: SourceRef(id=1, channel_id=1, access_hash=1, title="a", head_msg_id=100, last_msg_id=40),
        2: SourceRef(id=2, channel_id=2, access_hash=2, title="b", head_msg_id=200, last_msg_id=140),
        3: SourceRef(id=3, channel_id=3, access_hash=3, title="c", head_msg_id=300, last_msg_id=300),
    }
    runtime = SimpleNamespace(
        sources=sources,
        _catchup_window=lambda: [sources[1], sources[2]],
        throttled_for=lambda: 4.5,
        sender=None,
    )
    runtimes = SimpleNamespace(runtimes={7: runtime})

    body = await routes_debug.inspect_catchup(runtimes=runtimes, _user=None)

    state = body["7"]
    assert state["sources"] == 3
    assert state["due"] == 2
    assert state["used"] == 0
    assert state["hot"] == 0
    assert state["throttled_for"] == 4.5
    assert state["pacer"] == {"download_rate": None, "upload_rate": None}
    # Both stale channels report the same lag; the in-sync one is left out.
    assert [item["title"] for item in state["worst_lag"]] == ["a", "b"]
