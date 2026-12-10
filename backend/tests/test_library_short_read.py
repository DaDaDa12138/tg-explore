"""AUD-014: a body that ends before its Content-Length must never be produced
silently. This covers the cache, the index preflight and the real uvicorn
socket behaviour (a short body aborts the connection)."""
from __future__ import annotations

import socket
import threading
import time

import httpx
import pytest
from app.library.cache import ChunkCache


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

    import asyncio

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
