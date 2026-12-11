"""AUD-014: a body that ends before its Content-Length must never be produced
silently. This covers the cache, the index preflight and the real uvicorn
socket behaviour (a short body aborts the connection)."""
from __future__ import annotations

import asyncio
import socket
import threading
import time

import httpx
import pytest
from app.library.cache import ChunkCache
from starlette.requests import ClientDisconnect


@pytest.fixture(autouse=True)
def _force_streaming(monkeypatch):
    # These tests exercise the StreamingResponse cancellation/short-body paths;
    # the production small-range buffer has its own socket test.
    from app.library import webdav as webdav_module

    monkeypatch.setattr(webdav_module, "BUFFERED_BODY_BYTES", 0)


def test_cache_reloads_a_truncated_chunk(tmp_path):
    cache = ChunkCache(tmp_path, max_bytes=1024 * 1024, chunk_bytes=8, min_free_bytes=0)
    path = cache.path_for(1, "a" * 64, 0, 0)
    path.parent.mkdir(parents=True)
    path.write_bytes(b"short")

    async def run():
        return await cache.get(
            library_id=1,
            sha256="a" * 64,
            part_idx=0,
            chunk_idx=0,
            loader=lambda: _full(),
            expected=8,
        )

    async def _full():
        return b"12345678"


    assert asyncio.run(run()) == b"12345678"
    assert path.read_bytes() == b"12345678"
    assert cache.hits == 0
    assert cache.misses == 1


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def test_uvicorn_aborts_a_short_body_and_a_preflight_stays_clean():
    import uvicorn
    from starlette.applications import Starlette
    from starlette.responses import Response, StreamingResponse
    from starlette.routing import Route

    async def short(request):
        async def body():
            yield b"12345"

        return StreamingResponse(
            body(),
            status_code=200,
            headers={"content-length": "10"},
            media_type="application/octet-stream",
        )

    async def guarded(request):
        # The real handler refuses an incomplete index before headers.
        return Response(b"file index is incomplete", status_code=500)

    app = Starlette(routes=[Route("/short", short), Route("/guarded", guarded)])
    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            app, host="127.0.0.1", port=port, log_level="critical", lifespan="off", http="httptools"
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 5
    while not server.started and time.time() < deadline:
        time.sleep(0.02)
    try:
        with httpx.Client(timeout=5) as client:
            with pytest.raises(httpx.RemoteProtocolError):
                client.get(f"http://127.0.0.1:{port}/short")
            clean = client.get(f"http://127.0.0.1:{port}/guarded")
            assert clean.status_code == 500
            assert clean.text == "file index is incomplete"
    finally:
        server.should_exit = True
        thread.join(timeout=5)


def test_webdav_refuses_a_gapped_index_before_headers(client, admin, tmp_path):
    from app.db.models import LIB_FILE_DONE, LibraryFile, LibraryPart

    async def seed():
        async with client.app.state.db.write() as session:
            from app.db.models import Account, Destination, Library

            account = Account(phone="+15550919", status="online")
            session.add(account)
            await session.flush()
            destination = Destination(
                account_id=account.id,
                channel_id=919001,
                access_hash=1,
                title="Gap channel",
                can_post=True,
                dismissed=False,
            )
            session.add(destination)
            await session.flush()
            library = Library(
                name="Gap library",
                account_id=account.id,
                destination_id=destination.id,
                channel_id=919001,
                channel_access_hash=1,
                channel_title="Gap channel",
                root=str(tmp_path),
                writable=False,
            )
            session.add(library)
            await session.flush()
            return int(library.id)

    library_id = client.portal.call(seed)
    token = client.post(
        f"/api/library/libraries/{library_id}/token", headers={"x-csrf-token": admin}
    ).json()["token"]
    (tmp_path / "movie.bin").write_bytes(b"x" * 300)

    async def add():
        async with client.app.state.db.write() as session:
            row = LibraryFile(
                library_id=library_id,
                rel_path="movie.bin",
                name="movie.bin",
                media_kind="video",
                size=300,
                sha256="b" * 64,
                status=LIB_FILE_DONE,
                part_count=2,
                mime="application/octet-stream",
                parts_json=[],
            )
            session.add(row)
            await session.flush()
            session.add_all(
                [
                    LibraryPart(file_id=row.id, idx=0, offset=0, length=100, message_id=1),
                    LibraryPart(file_id=row.id, idx=1, offset=200, length=100, message_id=2),
                ]
            )

    client.portal.call(add)
    got = client.get(f"/dav/{library_id}/movie.bin", auth=("dav", token))
    assert got.status_code == 500
    assert "index is incomplete" in got.text


class _ShortStreamer:
    async def iter_range(self, *args, **kwargs):
        yield b"12345"


class _DisconnectSend:
    async def __call__(self, message):
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            raise RuntimeError("Response content shorter than Content-Length")


@pytest.mark.asyncio
async def test_a_completed_short_body_is_not_hidden_by_a_late_disconnect(monkeypatch, caplog):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from app.library import webdav as webdav_module

    row = SimpleNamespace(
        id=1,
        rel_path="a.mp4",
        name="a.mp4",
        size=10,
        sha256="a" * 64,
        mime="video/mp4",
        uploaded_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    app = webdav_module.WebDAVApp(
        settings=SimpleNamespace(library_stream_concurrency=1, library_stream_slot_timeout=1),
        db=None,
        streamer=_ShortStreamer(),
        cache=None,
    )

    async def files(library, rel):
        return [row]

    async def parts(db, file_row):
        return []

    app._files = files
    monkeypatch.setattr(webdav_module, "load_parts", parts)

    async def receive():
        return {"type": "http.disconnect"}

    with caplog.at_level("ERROR"):
        with pytest.raises(RuntimeError, match="shorter than Content-Length"):
            await app._get(
                {"type": "http", "method": "GET", "headers": [], "asgi": {"spec_version": "2.4"}},
                receive,
                _DisconnectSend(),
                SimpleNamespace(id=1),
                "a.mp4",
                head=False,
            )
    assert "short body after 5 of 10 bytes" in caplog.text


@pytest.mark.asyncio
async def test_a_full_body_closed_by_the_peer_is_not_a_short_read(monkeypatch, caplog):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from app.library import webdav as webdav_module

    row = SimpleNamespace(
        id=2,
        rel_path="b.jpg",
        name="b.jpg",
        size=5,
        sha256="b" * 64,
        mime="image/jpeg",
        uploaded_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    app = webdav_module.WebDAVApp(
        settings=SimpleNamespace(library_stream_concurrency=1, library_stream_slot_timeout=1),
        db=None,
        streamer=_ShortStreamer(),
        cache=None,
    )

    async def files(library, rel):
        return [row]

    async def parts(db, file_row):
        return []

    app._files = files
    monkeypatch.setattr(webdav_module, "load_parts", parts)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    with caplog.at_level("INFO"):
        await app._get(
            {"type": "http", "method": "GET", "headers": [], "asgi": {"spec_version": "2.4"}},
            receive,
            _DisconnectSend(),
            SimpleNamespace(id=1),
            "b.jpg",
            head=False,
        )
    assert "client closed after the full 5-byte body" in caplog.text



@pytest.mark.asyncio
async def test_an_incomplete_body_cancelled_by_the_client_is_not_an_error(monkeypatch, caplog):
    """BaseHTTPMiddleware hides http.disconnect; a cancelled iterator is not a short read."""
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from app.library import webdav as webdav_module

    class _CancelAfterOneChunk:
        def __init__(self, body, **_kwargs):
            self.body = body

        async def __call__(self, scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            chunk = await anext(self.body)
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
            await self.body.aclose()
            raise RuntimeError("Response content shorter than Content-Length")

    class _Streamer:
        async def iter_range(self, *_args, **_kwargs):
            yield b"12345"
            yield b"67890"

    class _Send:
        async def __call__(self, _message):
            return None

    row = SimpleNamespace(
        id=1,
        rel_path="c.jpg",
        name="c.jpg",
        size=10,
        sha256="c" * 64,
        mime="image/jpeg",
        uploaded_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    app = webdav_module.WebDAVApp(
        settings=SimpleNamespace(library_stream_concurrency=1, library_stream_slot_timeout=1),
        db=None,
        streamer=_Streamer(),
        cache=None,
    )

    async def files(library, rel):
        return [row]

    async def parts(db, file_row):
        return []

    app._files = files
    monkeypatch.setattr(webdav_module, "StreamingResponse", _CancelAfterOneChunk)
    monkeypatch.setattr(webdav_module, "load_parts", parts)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    with caplog.at_level("INFO"):
        await app._get(
            {"type": "http", "method": "GET", "headers": [], "asgi": {"spec_version": "2.4"}},
            receive,
            _Send(),
            SimpleNamespace(id=1),
            "c.jpg",
            head=False,
        )

    assert "client closed after 5 of 10 bytes" in caplog.text
    assert app._stream_slots._value == 1


@pytest.mark.asyncio
async def test_a_streamer_failure_is_not_relabelled_as_a_client_close(monkeypatch, caplog):
    """A generator exception after bytes must keep its upstream diagnosis."""
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from app.library import webdav as webdav_module

    class _FailAfterOneChunk:
        def __init__(self, body, **_kwargs):
            self.body = body

        async def __call__(self, scope, receive, send):
            await send({"type": "http.response.start", "status": 200, "headers": []})
            chunk = await anext(self.body)
            await send({"type": "http.response.body", "body": chunk, "more_body": True})
            try:
                await anext(self.body)
            except ValueError:
                pass
            raise RuntimeError("Response content shorter than Content-Length")

    class _FailingStreamer:
        async def iter_range(self, *_args, **_kwargs):
            yield b"12345"
            raise ValueError("upstream read failed")

    class _Send:
        async def __call__(self, _message):
            return None

    row = SimpleNamespace(
        id=3,
        rel_path="d.jpg",
        name="d.jpg",
        size=10,
        sha256="d" * 64,
        mime="image/jpeg",
        uploaded_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    app = webdav_module.WebDAVApp(
        settings=SimpleNamespace(library_stream_concurrency=1, library_stream_slot_timeout=1),
        db=None,
        streamer=_FailingStreamer(),
        cache=None,
    )

    async def files(library, rel):
        return [row]

    async def parts(db, file_row):
        return []

    app._files = files
    monkeypatch.setattr(webdav_module, "StreamingResponse", _FailAfterOneChunk)
    monkeypatch.setattr(webdav_module, "load_parts", parts)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    with caplog.at_level("ERROR"):
        with pytest.raises(RuntimeError, match="shorter than Content-Length"):
            await app._get(
                {"type": "http", "method": "GET", "headers": [], "asgi": {"spec_version": "2.4"}},
                receive,
                _Send(),
                SimpleNamespace(id=1),
                "d.jpg",
                head=False,
            )
    assert "body failed after 5 of 10 bytes: ValueError: upstream read failed" in caplog.text
    assert "client closed after 5 of 10 bytes" not in caplog.text


@pytest.mark.asyncio
async def test_an_upstream_timeout_is_logged_as_a_failed_body(monkeypatch, caplog):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from app.library import webdav as webdav_module

    class _TimeoutStreamer:
        async def iter_range(self, *_args, **_kwargs):
            yield b"12345"
            raise TimeoutError("upstream read timed out")

    class _Send:
        async def __call__(self, _message):
            return None

    row = SimpleNamespace(
        id=3,
        rel_path="timeout.mp4",
        name="timeout.mp4",
        size=10,
        sha256="d" * 64,
        mime="video/mp4",
        uploaded_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    app = webdav_module.WebDAVApp(
        settings=SimpleNamespace(library_stream_concurrency=1, library_stream_slot_timeout=1),
        db=None,
        streamer=_TimeoutStreamer(),
        cache=None,
    )

    async def files(library, rel):
        return [row]

    async def parts(db, file_row):
        return []

    app._files = files
    monkeypatch.setattr(webdav_module, "load_parts", parts)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    with caplog.at_level("ERROR"):
        with pytest.raises((TimeoutError, ClientDisconnect)):
            await app._get(
                {"type": "http", "method": "GET", "headers": [], "asgi": {"spec_version": "2.4"}},
                receive,
                _Send(),
                SimpleNamespace(id=1),
                "timeout.mp4",
                head=False,
            )
    assert "body failed after 5 of 10 bytes" in caplog.text
    assert "TimeoutError" in caplog.text
    assert app._stream_slots._value == 1


@pytest.mark.asyncio
async def test_a_shutdown_cancellation_is_not_logged_as_an_upstream_failure(monkeypatch, caplog):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    from app.library import webdav as webdav_module

    class _CancelledStreamer:
        async def iter_range(self, *_args, **_kwargs):
            yield b"12345"
            raise asyncio.CancelledError()

    class _Send:
        async def __call__(self, _message):
            return None

    row = SimpleNamespace(
        id=4,
        rel_path="shutdown.mp4",
        name="shutdown.mp4",
        size=10,
        sha256="e" * 64,
        mime="video/mp4",
        uploaded_at=datetime.now(timezone.utc),
        updated_at=datetime.now(timezone.utc),
        created_at=datetime.now(timezone.utc),
    )
    app = webdav_module.WebDAVApp(
        settings=SimpleNamespace(library_stream_concurrency=1, library_stream_slot_timeout=1),
        db=None,
        streamer=_CancelledStreamer(),
        cache=None,
    )

    async def files(library, rel):
        return [row]

    async def parts(db, file_row):
        return []

    app._files = files
    monkeypatch.setattr(webdav_module, "load_parts", parts)

    async def receive():
        return {"type": "http.request", "body": b"", "more_body": False}

    with caplog.at_level("ERROR"):
        with pytest.raises((asyncio.CancelledError, RuntimeError)):
            await app._get(
                {"type": "http", "method": "GET", "headers": [], "asgi": {"spec_version": "2.4"}},
                receive,
                _Send(),
                SimpleNamespace(id=1),
                "shutdown.mp4",
                head=False,
            )
    assert "body failed" not in caplog.text
    assert app._stream_slots._value == 1
