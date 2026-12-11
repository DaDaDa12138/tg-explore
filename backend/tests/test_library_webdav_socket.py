"""AUD-002/014: a real TCP client that disconnects must release its stream slot.

The other WebDAV tests use the in-process ASGI client, where a cancelled body is
hard to observe. This module runs the complete application under uvicorn with a
real socket, seeds one indexed file through a test-only route, and then closes
the connection mid-body (and while waiting for a slot).
"""
from __future__ import annotations

import asyncio
import hashlib
import socket
import threading
import time

import httpx
import pytest
from app.config import Settings

TOKEN = "socket-test-token"
SIZE = 9 * 1024 * 1024
IMAGE_SIZE = 4 * 1024 * 1024
EXACT_SIZE = 8 * 1024 * 1024


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _seed(request):
    import traceback

    from app.db.models import (
        LIB_FILE_DONE,
        Account,
        Destination,
        Library,
        LibraryFile,
        LibraryPart,
    )
    from starlette.responses import JSONResponse, PlainTextResponse

    try:
      async with request.app.state.db.write() as session:
        account = Account(phone="+15550000001", status="online")
        session.add(account)
        await session.flush()
        destination = Destination(
            account_id=account.id,
            channel_id=990001,
            access_hash=1,
            title="Socket channel",
            can_post=True,
            dismissed=False,
        )
        session.add(destination)
        await session.flush()
        library = Library(
            name="Socket library",
            account_id=account.id,
            destination_id=destination.id,
            channel_id=990001,
            channel_access_hash=1,
            channel_title="Socket channel",
            root=str(request.app.state.settings.data_dir),
            writable=False,
            dav_token_hash=hashlib.sha256(TOKEN.encode()).hexdigest(),
        )
        session.add(library)
        await session.flush()
        file_row = LibraryFile(
            library_id=library.id,
            rel_path="movie.bin",
            name="movie.bin",
            media_kind="video",
            size=SIZE,
            sha256="c" * 64,
            status=LIB_FILE_DONE,
            part_count=1,
            mime="application/octet-stream",
            parts_json=[],
        )
        session.add(file_row)
        await session.flush()
        session.add(
            LibraryPart(
                file_id=file_row.id, idx=0, offset=0, length=SIZE, message_id=7001
            )
        )
        image_row = LibraryFile(
            library_id=library.id,
            rel_path="poster.jpg",
            name="poster.jpg",
            media_kind="image",
            size=IMAGE_SIZE,
            sha256="d" * 64,
            status=LIB_FILE_DONE,
            part_count=1,
            mime="image/jpeg",
            parts_json=[],
        )
        session.add(image_row)
        await session.flush()
        session.add(
            LibraryPart(
                file_id=image_row.id, idx=0, offset=0, length=IMAGE_SIZE, message_id=7002
            )
        )
        exact_row = LibraryFile(
            library_id=library.id,
            rel_path="exact.bin",
            name="exact.bin",
            media_kind="video",
            size=EXACT_SIZE,
            sha256="e" * 64,
            status=LIB_FILE_DONE,
            part_count=1,
            mime="application/octet-stream",
            parts_json=[],
        )
        session.add(exact_row)
        await session.flush()
        session.add(
            LibraryPart(
                file_id=exact_row.id, idx=0, offset=0, length=EXACT_SIZE, message_id=7003
            )
        )
        return JSONResponse({"library": int(library.id)})
    except Exception:
        return PlainTextResponse(traceback.format_exc(), status_code=500)


@pytest.fixture
def live_app(tmp_path):
    from app.main import create_app
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    settings = Settings(
        data_dir=tmp_path,
        secret_key="socket-secret",
        library_stream_concurrency=2,
        library_stream_slot_timeout=5.0,
        telegram_api_id=1000001,
        telegram_api_hash="0123456789abcdef0123456789abcdef",
    )
    app = create_app(settings)

    async def hold(request):
        mount = next(r for r in app.routes if getattr(r, "name", None) == "library-dav").app
        for _ in range(2):
            await mount._stream_slots.acquire()
        return JSONResponse({"held": 2})

    async def release(request):
        mount = next(r for r in app.routes if getattr(r, "name", None) == "library-dav").app
        for _ in range(2):
            mount._stream_slots.release()
        return JSONResponse({"released": 2})

    app.router.routes.append(Route("/__seed", _seed, methods=["POST"]))
    app.router.routes.append(Route("/__hold", hold, methods=["POST"]))
    app.router.routes.append(Route("/__release", release, methods=["POST"]))
    yield app


def _start(app):
    import uvicorn

    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="info",
            lifespan="on",
            http="httptools",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.02)
    assert server.started, "uvicorn did not start"
    return server, thread, f"http://127.0.0.1:{port}"


def _stop(server, thread):
    server.should_exit = True
    thread.join(timeout=10)


def _slots(app):
    mount = next(r for r in app.routes if getattr(r, "name", None) == "library-dav").app
    return mount._stream_slots


def test_client_disconnect_mid_body_releases_the_slot(live_app):
    app = live_app
    seen = {"bytes": 0}

    async def slow_range(library, file_row, start, length):
        for offset in range(0, length, 64 * 1024):
            await asyncio.sleep(0.01)
            chunk = b"x" * min(64 * 1024, length - offset)
            seen["bytes"] += len(chunk)
            yield chunk

    app.state.library_streamer.iter_range = slow_range
    server, thread, base = _start(app)
    try:
        with httpx.Client(timeout=10) as client:
            seed = client.post(f"{base}/__seed")
            assert seed.status_code == 200, seed.text
            library = seed.json()["library"]
            url = f"{base}/dav/{library}/movie.bin"
            auth = ("dav", TOKEN)
            with client.stream("GET", url, auth=auth) as response:
                assert response.status_code == 200
                next(response.iter_bytes(1024))
            slots = _slots(app)
            deadline = time.time() + 5
            while slots._value != 2 and time.time() < deadline:
                time.sleep(0.02)
            assert slots._value == 2, "a disconnected body leaked its slot"
            assert seen["bytes"] < SIZE, "the server should have stopped early"

            async def fast_range(library, file_row, start, length):
                yield b"y" * length

            app.state.library_streamer.iter_range = fast_range
            again = client.get(url, auth=auth)
            assert again.status_code == 200
            assert len(again.content) == SIZE
            assert slots._value == 2
    finally:
        _stop(server, thread)


def test_client_timeout_while_waiting_for_a_slot_does_not_leak(live_app):
    app = live_app
    server, thread, base = _start(app)
    try:
        with httpx.Client(timeout=10) as client:
            seed = client.post(f"{base}/__seed")
            assert seed.status_code == 200, seed.text
            library = seed.json()["library"]
            assert client.post(f"{base}/__hold").status_code == 200
            slots = _slots(app)
            assert slots._value == 0
            mount = next(r for r in app.routes if getattr(r, "name", None) == "library-dav").app
            mount.settings.library_stream_slot_timeout = 0.2
            with pytest.raises(httpx.TimeoutException):
                client.get(f"{base}/dav/{library}/movie.bin", auth=("dav", TOKEN), timeout=0.1)
            assert slots._value == 0
            assert client.post(f"{base}/__release").status_code == 200

            async def fast_range(library, file_row, start, length):
                yield b"z" * length

            app.state.library_streamer.iter_range = fast_range
            ok = client.get(f"{base}/dav/{library}/movie.bin", auth=("dav", TOKEN))
            assert ok.status_code == 200
            assert len(ok.content) == SIZE
            assert slots._value == 2
    finally:
        _stop(server, thread)


def test_image_range_disconnect_does_not_produce_a_short_body_error(live_app, caplog):
    """A 206 image probe that closes early must release the slot without a 500-level log."""
    import logging

    app = live_app
    seen = {"bytes": 0}

    async def slow_image(library, file_row, start, length):
        for offset in range(0, length, 64 * 1024):
            await asyncio.sleep(0.01)
            chunk = b"i" * min(64 * 1024, length - offset)
            seen["bytes"] += len(chunk)
            yield chunk

    app.state.library_streamer.iter_range = slow_image
    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    capture = _Capture()
    uvicorn_log = logging.getLogger("uvicorn.error")
    uvicorn_log.addHandler(capture)
    server, thread, base = _start(app)
    try:
        with httpx.Client(timeout=10) as client:
            seed = client.post(f"{base}/__seed")
            assert seed.status_code == 200, seed.text
            library = seed.json()["library"]
            url = f"{base}/dav/{library}/poster.jpg"
            with caplog.at_level(logging.ERROR, logger="uvicorn.error"):
                with client.stream(
                    "GET", url, auth=("dav", TOKEN), headers={"Range": "bytes=0-1048575"}
                ) as response:
                    assert response.status_code == 206
                    next(response.iter_bytes(1024))
            deadline = time.time() + 5
            while _slots(app)._value != 2 and time.time() < deadline:
                time.sleep(0.02)
            assert _slots(app)._value == 2
            # A buffered image is read in full before the single body frame;
            # a streaming response would stop near the first client read.
            assert seen["bytes"] == 1024 * 1024
            assert "Response content shorter than Content-Length" not in caplog.text
            assert "Traceback" not in caplog.text
            assert not any(
                "Response content shorter than Content-Length" in record.getMessage()
                for record in records
            ), [record.getMessage() for record in records]
            assert not any(
                "ASGI callable returned without completing response" in record.getMessage()
                for record in records
            ), [record.getMessage() for record in records]
    finally:
        uvicorn_log.removeHandler(capture)
        _stop(server, thread)


def test_image_full_body_close_does_not_log_asgi_incomplete(live_app):
    """A small complete image response must not leave uvicorn mid-response."""
    import logging

    app = live_app

    async def fast_image(library, file_row, start, length):
        yield b"i" * length

    app.state.library_streamer.iter_range = fast_image
    records: list[logging.LogRecord] = []

    class _Capture(logging.Handler):
        def emit(self, record):
            records.append(record)

    capture = _Capture()
    uvicorn_log = logging.getLogger("uvicorn.error")
    uvicorn_log.addHandler(capture)
    server, thread, base = _start(app)
    try:
        with httpx.Client(timeout=10) as client:
            seed = client.post(f"{base}/__seed")
            assert seed.status_code == 200, seed.text
            library = seed.json()["library"]
            url = f"{base}/dav/{library}/poster.jpg"
            with client.stream(
                "GET", url, auth=("dav", TOKEN), headers={"Range": "bytes=0-4095"}
            ) as response:
                assert response.status_code == 206
                assert len(response.read()) == 4096
            time.sleep(0.1)
            assert not any(
                "ASGI callable returned without completing response" in record.getMessage()
                for record in records
            ), [record.getMessage() for record in records]
    finally:
        uvicorn_log.removeHandler(capture)
        _stop(server, thread)


def test_buffered_image_overlong_upstream_returns_500_and_releases_slot(live_app):
    app = live_app

    async def overlong(library, file_row, start, length):
        yield b"o" * (length + 1)

    app.state.library_streamer.iter_range = overlong
    server, thread, base = _start(app)
    try:
        with httpx.Client(timeout=10) as client:
            seed = client.post(f"{base}/__seed")
            assert seed.status_code == 200, seed.text
            library = seed.json()["library"]
            response = client.get(
                f"{base}/dav/{library}/poster.jpg",
                auth=("dav", TOKEN),
                headers={"Range": "bytes=0-1048575"},
            )
            assert response.status_code == 500
            assert _slots(app)._value == 2
    finally:
        _stop(server, thread)


def test_head_range_does_not_acquire_a_stream_slot(live_app):
    """HEAD returns the range headers without reading the body or taking a slot."""
    app = live_app
    server, thread, base = _start(app)
    try:
        with httpx.Client(timeout=10) as client:
            seed = client.post(f"{base}/__seed")
            assert seed.status_code == 200, seed.text
            library = seed.json()["library"]
            response = client.head(
                f"{base}/dav/{library}/poster.jpg",
                auth=("dav", TOKEN),
                headers={"Range": "bytes=0-4095"},
            )
            assert response.status_code == 206
            assert response.headers["content-length"] == "4096"
            assert response.headers["content-range"] == f"bytes 0-4095/{IMAGE_SIZE}"
            assert _slots(app)._value == 2
    finally:
        _stop(server, thread)


def test_unsatisfiable_range_returns_416_without_a_slot(live_app):
    app = live_app
    server, thread, base = _start(app)
    try:
        with httpx.Client(timeout=10) as client:
            seed = client.post(f"{base}/__seed")
            assert seed.status_code == 200, seed.text
            library = seed.json()["library"]
            response = client.get(
                f"{base}/dav/{library}/poster.jpg",
                auth=("dav", TOKEN),
                headers={"Range": f"bytes={IMAGE_SIZE + 1}-"},
            )
            assert response.status_code == 416
            assert response.headers["content-range"] == f"bytes */{IMAGE_SIZE}"
            assert _slots(app)._value == 2
    finally:
        _stop(server, thread)


def test_full_buffered_image_returns_exact_bytes_and_releases_slot(live_app):
    app = live_app

    async def fast_image(library, file_row, start, length):
        yield b"i" * length

    app.state.library_streamer.iter_range = fast_image
    server, thread, base = _start(app)
    try:
        with httpx.Client(timeout=10) as client:
            seed = client.post(f"{base}/__seed")
            assert seed.status_code == 200, seed.text
            library = seed.json()["library"]
            response = client.get(
                f"{base}/dav/{library}/poster.jpg",
                auth=("dav", TOKEN),
            )
            assert response.status_code == 200
            assert len(response.content) == IMAGE_SIZE
            assert _slots(app)._value == 2
    finally:
        _stop(server, thread)


def test_exact_eight_mib_boundary_is_buffered(live_app):
    """At exactly 8 MiB the body must be one frame, not a StreamingResponse."""
    app = live_app

    async def fast(library, file_row, start, length):
        yield b"e" * length

    app.state.library_streamer.iter_range = fast
    server, thread, base = _start(app)
    try:
        with httpx.Client(timeout=20) as client:
            seed = client.post(f"{base}/__seed")
            assert seed.status_code == 200, seed.text
            library = seed.json()["library"]
            response = client.get(
                f"{base}/dav/{library}/exact.bin",
                auth=("dav", TOKEN),
            )
            assert response.status_code == 200
            assert len(response.content) == EXACT_SIZE
            assert _slots(app)._value == 2
    finally:
        _stop(server, thread)
