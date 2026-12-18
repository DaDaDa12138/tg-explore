"""Cache budget and verification-history regression tests."""
from __future__ import annotations

import pytest
from app.db.models import (
    LIB_CHECK_FAILED,
    LIB_CHECK_OK,
    LIB_FILE_DONE,
    LIB_PART_VERIFIED,
    LibraryFile,
    LibraryFileCheck,
    LibraryPart,
)
from app.library import uploader, verification
from app.library.cache import ChunkCache


@pytest.mark.asyncio
async def test_cache_hard_cap_holds_with_64k_chunks(tmp_path):
    cache = ChunkCache(
        tmp_path / "cache",
        max_bytes=64 * 1024,
        chunk_bytes=64 * 1024,
        min_free_bytes=0,
        guard_reserve_bytes=0,
    )
    block = b"x" * (64 * 1024)

    async def loader():
        return block

    for idx in range(3):
        data = await cache.get(
            library_id=1,
            sha256="a" * 64,
            part_idx=0,
            chunk_idx=idx,
            loader=loader,
            expected=len(block),
        )
        assert data == block
    stats = cache.stats()
    assert stats["bytes"] <= cache.max_bytes
    assert stats["chunks"] <= 1
    assert cache.evictions >= 2
    # One directory per part namespace, not one per chunk.
    namespaces = [p for p in (tmp_path / "cache").rglob("0.bin")]
    assert len(namespaces) <= 1


@pytest.mark.asyncio
async def test_cache_eviction_never_removes_tmp_or_foreign_files(tmp_path):
    cache = ChunkCache(
        tmp_path / "cache",
        max_bytes=1024,
        chunk_bytes=1024,
        min_free_bytes=0,
    )
    cache.root.mkdir(parents=True, exist_ok=True)
    keep = cache.root / ".in-flight.tmp"
    keep.write_bytes(b"x")
    foreign = cache.root / "keep.txt"
    foreign.write_bytes(b"y")

    async def loader():
        return b"x" * 1024

    await cache.get(
        library_id=1,
        sha256="b" * 64,
        part_idx=0,
        chunk_idx=0,
        loader=loader,
        expected=1024,
    )
    cache.evict()
    assert keep.exists()
    assert foreign.exists()


@pytest.mark.asyncio
async def test_cache_separates_account_and_document_identity(tmp_path):
    cache = ChunkCache(tmp_path / "cache", max_bytes=1024**2, chunk_bytes=64, min_free_bytes=0)
    calls = []

    async def loader():
        calls.append(1)
        return b"x" * 64

    await cache.get(
        library_id=1, sha256="a" * 64, part_idx=0, chunk_idx=0,
        loader=loader, expected=64, version="v1", account_id=1, document_id="d1",
    )
    await cache.get(
        library_id=1, sha256="a" * 64, part_idx=0, chunk_idx=0,
        loader=loader, expected=64, version="v1", account_id=2, document_id="d1",
    )
    await cache.get(
        library_id=1, sha256="a" * 64, part_idx=0, chunk_idx=0,
        loader=loader, expected=64, version="v1", account_id=1, document_id="d2",
    )
    assert len(calls) == 3


async def test_detail_latest_failure_keeps_historical_full_success(client, admin):
    library_id = _seed_for(client)

    async def setup():
        async with client.app.state.db.write() as session:
            row = LibraryFile(
                library_id=library_id,
                rel_path="Movies/a.mp4",
                name="a.mp4",
                size=10,
                part_count=1,
                parts_json=[{"idx": 0, "offset": 0, "length": 10, "message_id": 10, "channel_id": 777001}],
                status=LIB_FILE_DONE,
            )
            session.add(row)
            await session.flush()
            part = LibraryPart(
                file_id=row.id, idx=0, offset=0, length=10,
                message_id=10, channel_id=777001, status=LIB_PART_VERIFIED,
            )
            session.add(part)
            await session.flush()
            version = uploader.file_version(10, int(row.mtime_ns or 0))
            digest = verification.layout_hash(row.id, version, 1, 777001, [part])
            session.add(
                LibraryFileCheck(
                    file_id=row.id, library_id=library_id, account_id=1,
                    channel_id=777001, file_version=version, layout_hash=digest,
                    mode="full", result=LIB_CHECK_OK, finished_at=None,
                )
            )
            session.add(
                LibraryFileCheck(
                    file_id=row.id, library_id=library_id, account_id=1,
                    channel_id=777001, file_version=version, layout_hash=digest,
                    mode="size", result=LIB_CHECK_FAILED, error_category="timeout",
                )
            )
            await session.flush()
            return row.id

    file_id = client.portal.call(setup)
    response = client.get(
        f"/api/library/entries/{file_id}?library_id={library_id}",
        headers={"x-csrf-token": admin},
    )
    assert response.status_code == 200, response.text
    storage = response.json()["storage"]
    assert storage["remote_state"] == "checked_failed"
    assert storage["latest_check"]["result"] == "failed"
    assert storage["latest_success"]["mode"] == "full"
    assert storage["latest_content_success"]["mode"] == "full"
    assert storage["content_state"] == "full_match"
    assert "path" not in response.text.lower().replace("rel_path", "")


def _seed_for(client):
    async def seed():
        from app.db.models import Account, Destination, Library

        async with client.app.state.db.write() as session:
            account = Account(phone="+15559999", status="online")
            session.add(account)
            await session.flush()
            dest = Destination(
                account_id=account.id, channel_id=777001, access_hash=1,
                title="Library", can_post=True, dismissed=False,
            )
            session.add(dest)
            await session.flush()
            library = Library(
                name="Evidence", account_id=account.id, destination_id=dest.id,
                channel_id=777001, channel_access_hash=1, channel_title="Library",
            )
            session.add(library)
            await session.flush()
            return library.id

    return client.portal.call(seed)
