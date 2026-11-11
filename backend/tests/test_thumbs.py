"""Thumbnails are fetched once, cached on disk, and never cached when empty."""
from __future__ import annotations

import os
from types import SimpleNamespace

import pytest
from app.db.models import Account, Delivery, Destination, Route
from app.telegram import thumbs
from fastapi import HTTPException


class FakeClient:
    def __init__(self, payload: bytes | None = b"jpeg-bytes", message=None):
        self.payload = payload
        self.message = message if message is not None else SimpleNamespace(id=42)
        self.downloads = 0

    async def get_messages(self, peer, ids):
        return self.message

    async def download_media(self, message, file, thumb=None):
        self.downloads += 1
        if self.payload:
            file.write(self.payload)
        return None


class FakePacer:
    def __init__(self):
        self.waits = 0

    async def wait(self):
        self.waits += 1


def _runtime(settings, client):
    return SimpleNamespace(
        account_id=1,
        settings=settings,
        client=client,
        sender=SimpleNamespace(download_pacer=FakePacer()),
        sources={555: SimpleNamespace(access_hash=1234)},
        thumb_gate=None,
    )


async def test_a_thumbnail_is_fetched_once_and_then_read_from_disk(settings):
    client = FakeClient()
    runtime = _runtime(settings, client)
    first = await thumbs.fetch(runtime, 555, 42)
    second = await thumbs.fetch(runtime, 555, 42)
    assert first == second == b"jpeg-bytes"
    assert client.downloads == 1
    assert thumbs.thumb_path(settings, 1, 555, 42).is_file()


async def test_an_account_that_is_not_connected_says_so(settings):
    runtime = _runtime(settings, None)
    with pytest.raises(thumbs.ThumbUnavailable):
        await thumbs.fetch(runtime, 555, 42)


async def test_a_message_that_no_longer_exists_is_unavailable(settings):
    client = FakeClient()
    client.message = None
    runtime = _runtime(settings, client)
    with pytest.raises(thumbs.ThumbUnavailable):
        await thumbs.fetch(runtime, 555, 42)


async def test_a_message_without_a_static_thumbnail_is_unavailable_and_not_cached(settings):
    client = FakeClient(payload=None)
    runtime = _runtime(settings, client)
    with pytest.raises(thumbs.ThumbUnavailable):
        await thumbs.fetch(runtime, 555, 42)
    assert not thumbs.thumb_path(settings, 1, 555, 42).exists()


async def test_an_empty_cached_file_is_refetched(settings):
    path = thumbs.thumb_path(settings, 1, 555, 42)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"")
    client = FakeClient()
    data = await thumbs.fetch(_runtime(settings, client), 555, 42)
    assert data == b"jpeg-bytes"
    assert client.downloads == 1


async def _seed_delivery(db):
    async with db.write() as session:
        session.add(Account(id=1, phone="+10000000004"))
    async with db.write() as session:
        session.add(Destination(id=1, account_id=1, channel_id=777, title="目标频道"))
        session.add(Route(id=1, account_id=1, destination_id=1, mode="forward"))
    async with db.write() as session:
        session.add(
            Delivery(
                route_id=1,
                source_id=None,
                src_channel_id=555,
                src_msg_id=42,
                dst_channel_id=777,
                status="sent",
            )
        )


async def test_the_endpoint_serves_the_thumbnail_with_a_long_cache(db, settings):
    from app.api.routes_stats import delivery_thumb

    await _seed_delivery(db)
    runtime = _runtime(settings, FakeClient())
    response = await delivery_thumb(
        delivery_id=1, db=db, runtimes=SimpleNamespace(get=lambda _id: runtime), _user=None
    )
    assert response.body == b"jpeg-bytes"
    assert response.media_type == "image/jpeg"
    assert "max-age=604800" in response.headers["cache-control"]


async def test_the_endpoint_says_conflict_when_the_account_is_offline(db, settings):
    from app.api.routes_stats import delivery_thumb

    await _seed_delivery(db)
    runtime = _runtime(settings, None)
    with pytest.raises(HTTPException) as info:
        await delivery_thumb(
            delivery_id=1, db=db, runtimes=SimpleNamespace(get=lambda _id: runtime), _user=None
        )
    assert info.value.status_code == 409


async def test_an_unknown_delivery_has_no_thumbnail(db, settings):
    from app.api.routes_stats import delivery_thumb

    await _seed_delivery(db)
    runtime = _runtime(settings, FakeClient())
    with pytest.raises(HTTPException) as info:
        await delivery_thumb(
            delivery_id=999, db=db, runtimes=SimpleNamespace(get=lambda _id: runtime), _user=None
        )
    assert info.value.status_code == 404


async def test_prune_removes_only_old_thumbnails(settings):
    fresh = thumbs.thumb_path(settings, 1, 555, 1)
    old = thumbs.thumb_path(settings, 1, 555, 2)
    for path in (fresh, old):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"x")
    stale = 1_600_000_000
    os.utime(old, (stale, stale))
    assert thumbs.prune(settings, 30) == 1
    assert fresh.is_file()
    assert not old.exists()


async def test_prune_is_a_no_op_when_retention_is_off(settings):
    path = thumbs.thumb_path(settings, 1, 555, 3)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x")
    os.utime(path, (1_600_000_000, 1_600_000_000))
    assert thumbs.prune(settings, 0) == 0
    assert path.is_file()
