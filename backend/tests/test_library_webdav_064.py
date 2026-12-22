"""064: WebDAV diagnostics must follow real ASGI send boundaries."""
from __future__ import annotations

from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from app.library import webdav as webdav_module
from app.library.read_diagnostics import ReadDiagnostics


def _row(size: int = 10):
    return SimpleNamespace(
        id=1,
        rel_path="a.mp4",
        name="a.mp4",
        size=size,
        sha256="a" * 64,
        mime="video/mp4",
        uploaded_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )


def _scope():
    return {
        "type": "http",
        "method": "GET",
        "headers": [],
        "asgi": {"spec_version": "2.4"},
    }


async def _receive():
    return {"type": "http.request", "body": b"", "more_body": False}


class _Send:
    def __init__(self, *, fail_body: bool = False, fail_terminal: bool = False) -> None:
        self.messages = []
        self.fail_body = fail_body
        self.fail_terminal = fail_terminal

    async def __call__(self, message):
        kind = message.get("type")
        if kind == "http.response.body":
            if self.fail_body:
                raise RuntimeError("socket write failed")
            if self.fail_terminal and not message.get("more_body", False):
                raise RuntimeError("Response content shorter than Content-Length")
        self.messages.append(message)


class _ShortStreamer:
    async def iter_range(self, *args, **kwargs):
        yield b"1234567890"


@pytest.mark.asyncio
async def test_send_failure_does_not_count_unaccepted_bytes(monkeypatch):
    diagnostics = ReadDiagnostics()
    app = webdav_module.WebDAVApp(
        settings=SimpleNamespace(library_stream_concurrency=1, library_stream_slot_timeout=1),
        db=None,
        streamer=_ShortStreamer(),
        cache=None,
        diagnostics=diagnostics,
    )

    async def files(library, rel):
        return [_row()]

    async def parts(db, file_row):
        return []

    app._files = files
    monkeypatch.setattr(webdav_module, "load_parts", parts)
    send = _Send(fail_body=True)
    with pytest.raises(RuntimeError, match="socket write failed"):
        await app._get(_scope(), _receive, send, SimpleNamespace(id=1, account_id=2), "a.mp4", head=False)

    snap = diagnostics.snapshot(1, 2)
    assert snap["summary"]["media_requests"] == 1
    assert snap["summary"]["failed"] == 1
    assert snap["summary"]["bytes_sent"] == 0
    assert snap["summary"]["server_first_body_ms"]["samples"] == 0
    assert app._stream_slots._value == 1


@pytest.mark.asyncio
async def test_identity_lock_failure_is_before_headers_and_sends_no_media(monkeypatch):
    diagnostics = ReadDiagnostics()

    class _Plan:
        identity_locked = False
        touched_parts = {0: object()}
        legacy_touched_parts = 1

    class _Streamer:
        async def build_read_plan(self, library, row, start, length, *, parts=None):
            return _Plan()

        async def lock_read_plan(self, plan, library, *, observer=None):
            raise TimeoutError("upstream read timed out")

    app = webdav_module.WebDAVApp(
        settings=SimpleNamespace(library_stream_concurrency=1, library_stream_slot_timeout=1),
        db=None,
        streamer=_Streamer(),
        cache=None,
        diagnostics=diagnostics,
    )

    async def files(library, rel):
        return [_row()]

    async def parts(db, file_row):
        return [{"idx": 0, "offset": 0, "length": 10, "message_id": 1}]

    app._files = files
    monkeypatch.setattr(webdav_module, "load_parts", parts)
    send = _Send()
    await app._get(_scope(), _receive, send, SimpleNamespace(id=1, account_id=2), "a.mp4", head=False)

    starts = [m for m in send.messages if m["type"] == "http.response.start"]
    assert starts and starts[0]["status"] == 503
    assert not any(
        m["type"] == "http.response.body" and m.get("body", b"") == b"1234567890"
        for m in send.messages
    )
    snap = diagnostics.snapshot(1, 2)
    assert snap["summary"]["failed"] == 1
    assert snap["summary"]["bytes_sent"] == 0
    assert snap["summary"]["legacy_touched_parts"] == 1
    assert snap["summary"]["identity_lock_calls"] == 0
    assert app._stream_slots._value == 1


@pytest.mark.asyncio
async def test_terminal_send_failure_is_not_complete(monkeypatch):
    diagnostics = ReadDiagnostics()
    monkeypatch.setattr(webdav_module, "BUFFERED_BODY_BYTES", 0)
    app = webdav_module.WebDAVApp(
        settings=SimpleNamespace(library_stream_concurrency=1, library_stream_slot_timeout=1),
        db=None,
        streamer=_ShortStreamer(),
        cache=None,
        diagnostics=diagnostics,
    )

    async def files(library, rel):
        return [_row()]

    async def parts(db, file_row):
        return []

    app._files = files
    monkeypatch.setattr(webdav_module, "load_parts", parts)
    send = _Send(fail_terminal=True)
    await app._get(_scope(), _receive, send, SimpleNamespace(id=1, account_id=2), "a.mp4", head=False)

    snap = diagnostics.snapshot(1, 2)
    assert snap["summary"]["completed"] == 0
    assert snap["summary"]["cancelled"] == 1
    assert snap["summary"]["bytes_sent"] == 10
    assert app._stream_slots._value == 1


@pytest.mark.asyncio
async def test_get_loads_parts_once_and_reuses_the_immutable_plan(monkeypatch):
    diagnostics = ReadDiagnostics()
    calls = {"parts": 0, "plans": [], "plan_objects": [], "iter_plan": None}

    class _Plan:
        identity_locked = True
        touched_parts = {0: object()}
        legacy_touched_parts = 0

    class _Streamer:
        async def build_read_plan(self, library, row, start, length, *, parts=None):
            calls["plans"].append(parts)
            plan = _Plan()
            calls["plan_objects"].append(plan)
            return plan

        async def iter_range(self, library, row, start, length, *, observer=None, plan=None):
            calls["iter_plan"] = plan
            yield b"1234567890"

    app = webdav_module.WebDAVApp(
        settings=SimpleNamespace(library_stream_concurrency=1, library_stream_slot_timeout=1),
        db=None,
        streamer=_Streamer(),
        cache=None,
        diagnostics=diagnostics,
    )

    async def files(library, rel):
        return [_row()]

    async def parts(db, file_row):
        calls["parts"] += 1
        if calls["parts"] == 1:
            return [{"idx": 0, "offset": 0, "length": 10, "message_id": 1}]
        raise AssertionError("parts were loaded a second time")

    app._files = files
    monkeypatch.setattr(webdav_module, "load_parts", parts)
    send = _Send()
    await app._get(_scope(), _receive, send, SimpleNamespace(id=1, account_id=2), "a.mp4", head=False)

    assert calls["parts"] == 1
    assert len(calls["plans"]) == 1
    assert calls["iter_plan"] is calls["plan_objects"][0]
    assert diagnostics.snapshot(1, 2)["summary"]["completed"] == 1


@pytest.mark.asyncio
async def test_streaming_send_failure_does_not_count_unaccepted_bytes(monkeypatch):
    diagnostics = ReadDiagnostics()
    monkeypatch.setattr(webdav_module, "BUFFERED_BODY_BYTES", 0)
    app = webdav_module.WebDAVApp(
        settings=SimpleNamespace(library_stream_concurrency=1, library_stream_slot_timeout=1),
        db=None,
        streamer=_ShortStreamer(),
        cache=None,
        diagnostics=diagnostics,
    )

    async def files(library, rel):
        return [_row()]

    async def parts(db, file_row):
        return []

    app._files = files
    monkeypatch.setattr(webdav_module, "load_parts", parts)
    send = _Send(fail_body=True)
    with pytest.raises(RuntimeError, match="socket write failed"):
        await app._get(_scope(), _receive, send, SimpleNamespace(id=1, account_id=2), "a.mp4", head=False)

    snap = diagnostics.snapshot(1, 2)
    assert snap["summary"]["media_requests"] == 1
    assert snap["summary"]["failed"] == 1
    assert snap["summary"]["bytes_sent"] == 0
    assert snap["summary"]["server_first_body_ms"]["samples"] == 0
    assert app._stream_slots._value == 1
