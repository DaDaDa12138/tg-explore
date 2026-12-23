"""053: immutable remote identity, source snapshots and strict cache boundaries."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from app.db.models import (
    LIB_CHECK_FAILED,
    LIB_CHECK_OK,
    LIB_FILE_DONE,
    LIB_PART_SENT,
    Account,
    Destination,
    Library,
    LibraryFile,
    LibraryFileCheck,
    LibraryJob,
    LibraryPart,
)
from app.library import importer, jobs, verification
from app.library.cache import ChunkCache, MessageCache, MissingPart
from app.library.stream import load_parts, parts_of
from telethon import types


def test_source_snapshot_detects_same_path_replacement(tmp_path):
    path = tmp_path / "a.bin"
    path.write_bytes(b"x" * 10)
    stat = path.stat()
    snapshot = verification.SourceSnapshot(
        path, tmp_path, stat.st_size, stat.st_mtime_ns, stat.st_ino, stat.st_dev
    )
    with snapshot.open() as handle:
        assert handle.read_range(0, 10) == b"x" * 10
        path.unlink()
        path.write_bytes(b"y" * 10)
        with pytest.raises(verification.VerificationError):
            handle.verify_unchanged()


def test_check_layout_rejects_missing_parts_json_keys():
    row = SimpleNamespace(
        id=1,
        size=10,
        part_count=1,
        parts_json=[{"idx": 0, "offset": 0, "length": 10}],
        deleted_at=None,
    )
    part = SimpleNamespace(
        idx=0,
        offset=0,
        length=10,
        message_id=10,
        channel_id=777001,
        document_id=0,
        document_size=0,
        remote_account_id=0,
    )
    library = SimpleNamespace(id=1, account_id=1, channel_id=777001)
    with pytest.raises(verification.VerificationError):
        verification.check_layout(row, [part], library)


def test_check_layout_rejects_duplicate_remote_message():
    row = SimpleNamespace(
        id=1,
        size=20,
        part_count=2,
        parts_json=[
            {"idx": 0, "offset": 0, "length": 10, "message_id": 10},
            {"idx": 1, "offset": 10, "length": 10, "message_id": 10},
        ],
        deleted_at=None,
    )
    parts = [
        SimpleNamespace(
            idx=index,
            offset=index * 10,
            length=10,
            message_id=10,
            channel_id=777001,
            document_id=0,
            document_size=0,
            remote_account_id=0,
        )
        for index in range(2)
    ]
    library = SimpleNamespace(id=1, account_id=1, channel_id=777001)
    with pytest.raises(verification.VerificationError):
        verification.check_layout(row, parts, library)


def test_parts_of_rejects_missing_identity_fields():
    row = SimpleNamespace(parts_json=[{"idx": 0, "offset": 0, "length": 10}])
    with pytest.raises(MissingPart):
        parts_of(row)


def test_chunk_cache_does_not_serve_symlink(tmp_path):
    cache = ChunkCache(tmp_path / "cache", max_bytes=1024 * 1024, chunk_bytes=64, min_free_bytes=0)
    external = tmp_path / "external.bin"
    external.write_bytes(b"Z" * 64)
    path = cache.path_for(
        library_id=1,
        sha256="a" * 64,
        part_idx=0,
        chunk_idx=0,
        version="v",
        message_id=10,
        channel_id=777001,
        document_id="555",
        offset=0,
        part_length=64,
        account_id=1,
    )
    path.parent.mkdir(parents=True)
    path.symlink_to(external)

    async def loader():
        return b"x" * 64

    data = asyncio.run(
        cache.get(
            library_id=1,
            sha256="a" * 64,
            part_idx=0,
            chunk_idx=0,
            loader=loader,
            expected=64,
            version="v",
            message_id=10,
            channel_id=777001,
            document_id="555",
            offset=0,
            part_length=64,
            account_id=1,
        )
    )
    assert data == b"x" * 64
    assert external.read_bytes() == b"Z" * 64
    assert not path.is_symlink()


def test_message_cache_rejects_wrong_message_id():
    class Client:
        async def get_messages(self, peer, ids):
            return SimpleNamespace(
                id=int(ids) + 1,
                peer_id=types.PeerChannel(777001),
                chat_id=-1000000000777001,
                document=SimpleNamespace(id=555, size=10),
            )

    cache = MessageCache()
    runtime = SimpleNamespace(client=Client())
    library = SimpleNamespace(id=1, account_id=1, channel_id=777001, channel_access_hash=1)
    with pytest.raises(MissingPart, match="Telegram returned message"):
        asyncio.run(
            cache.get(
                runtime,
                library,
                10,
                version="v",
                channel_id=777001,
                document_id="555",
                document_size=10,
            )
        )


def _seed_remote_full(client, tmp_path):
    async def seed():
        async with client.app.state.db.write() as session:
            account = Account(phone="+15550553", status="online")
            session.add(account)
            await session.flush()
            destination = Destination(
                account_id=account.id,
                channel_id=777553,
                access_hash=123456,
                title="Remote full channel",
                can_post=True,
                dismissed=False,
            )
            session.add(destination)
            await session.flush()
            library = Library(
                name="Remote full library",
                account_id=account.id,
                destination_id=destination.id,
                channel_id=777553,
                channel_access_hash=123456,
                channel_title="Remote full channel",
                verify_mode="sample",
                root=str(tmp_path),
            )
            session.add(library)
            await session.flush()
            job = LibraryJob(
                library_id=library.id,
                kind="verify",
                root=str(tmp_path),
                paths_json=["a.bin"],
                options_json={"verify_mode": "full"},
                status="running",
                total=0,
            )
            session.add(job)
            await session.flush()
            parts_json = [
                {
                    "idx": 0,
                    "offset": 0,
                    "length": 10,
                    "message_id": 10,
                    "channel_id": 777553,
                    "document_id": 555,
                    "document_size": 10,
                    "remote_account_id": account.id,
                    "status": LIB_PART_SENT,
                }
            ]
            row = LibraryFile(
                library_id=library.id,
                job_id=job.id,
                rel_path="a.bin",
                name="a.bin",
                size=10,
                mtime_ns=1,
                sha256="a" * 64,
                hash_provenance="original_local_bound",
                version_uuid="v-remote-full",
                status=LIB_FILE_DONE,
                part_count=1,
                parts_json=parts_json,
            )
            session.add(row)
            await session.flush()
            job.options_json = {"verify_mode": "full", "file_id": row.id}
            part = LibraryPart(
                file_id=row.id,
                version_uuid=row.version_uuid,
                idx=0,
                offset=0,
                length=10,
                message_id=10,
                channel_id=777553,
                status=LIB_PART_SENT,
                send_random_id=42,
                document_id=555,
                document_size=10,
                remote_account_id=account.id,
            )
            session.add(part)
            await session.flush()
            return library.id, job.id, row.id, account.id

    return client.portal.call(seed)


async def test_remote_full_uses_trusted_hash_without_local_source(client, tmp_path):
    library_id, job_id, file_id, account_id = _seed_remote_full(client, tmp_path)
    calls = []

    class Messages:
        async def get(self, runtime, library, message_id, **kwargs):
            return SimpleNamespace(
                id=10,
                peer_id=types.PeerChannel(777553),
                chat_id=-1000000000777553,
                document=SimpleNamespace(id=555, size=10),
            )

    class Streamer:
        messages = Messages()

        async def hash_range(
                self, library, row, offset, length, *, force=False, parts=None
            ):
            calls.append((int(offset), int(length), bool(force)))
            return "a" * 64

    runtime = SimpleNamespace(account_id=account_id, client=object())
    worker = jobs.LibraryWorker(
        settings=client.app.state.settings,
        db=client.app.state.db,
        runtimes={account_id: runtime},
        streamer=Streamer(),
        cache=None,
    )
    async def run():
        async with client.app.state.db.read() as session:
            library = await session.get(Library, library_id)
            job = await session.get(LibraryJob, job_id)
        await worker._verify_job(job, library, tmp_path)

    await run()
    assert calls == [(0, 10, True)]
    async with client.app.state.db.read() as session:
        check = (
            await session.execute(
                LibraryFileCheck.__table__.select().where(LibraryFileCheck.job_id == job_id)
            )
        ).first()
    assert check is not None
    assert check.result == LIB_CHECK_OK, check._mapping.get("error_message")
    assert check.hash_source == "trusted_hash_vs_remote"
    assert check.bytes_checked == 10
    assert check.identity_state == "confirmed"


async def test_load_parts_prefers_child_identity(client, tmp_path):
    library_id, job_id, file_id, account_id = _seed_remote_full(client, tmp_path)

    async def read():
        async with client.app.state.db.read() as session:
            row = await session.get(LibraryFile, file_id)
        return await load_parts(client.app.state.db, row)

    parts = await read()
    assert parts[0]["document_id"] == 555
    assert parts[0]["remote_account_id"] == account_id
    assert parts[0]["message_id"] == 10


async def test_identity_mismatch_is_evidence_only(client, tmp_path):
    library_id, job_id, file_id, account_id = _seed_remote_full(client, tmp_path)

    async def set_size_mode():
        async with client.app.state.db.write() as session:
            job = await session.get(LibraryJob, job_id)
            job.options_json = {"verify_mode": "size", "file_id": file_id}

    client.portal.call(set_size_mode)

    class Messages:
        async def get(self, runtime, library, message_id, **kwargs):
            return SimpleNamespace(
                id=10,
                peer_id=types.PeerChannel(777553),
                chat_id=-1000000000777553,
                document=SimpleNamespace(id=556, size=10),
            )

    class Streamer:
        messages = Messages()

        async def hash_range(self, *args, **kwargs):
            raise AssertionError("size mode must not read content")

    runtime = SimpleNamespace(account_id=account_id, client=object())
    worker = jobs.LibraryWorker(
        settings=client.app.state.settings,
        db=client.app.state.db,
        runtimes={account_id: runtime},
        streamer=Streamer(),
        cache=None,
    )

    async def run():
        async with client.app.state.db.read() as session:
            library = await session.get(Library, library_id)
            job = await session.get(LibraryJob, job_id)
        await worker._verify_job(job, library, tmp_path)

    await run()
    async with client.app.state.db.read() as session:
        check = (
            await session.execute(
                LibraryFileCheck.__table__.select().where(LibraryFileCheck.job_id == job_id)
            )
        ).first()
        row = await session.get(LibraryFile, file_id)
    assert check is not None
    assert check.result == LIB_CHECK_FAILED
    assert check.identity_state == "mismatch"
    assert check.error_category == "integrity"
    assert check.error_message
    assert row.status == LIB_FILE_DONE


def test_manifest_import_preserves_identity_and_accepts_legacy_zero():
    payload = {
        "format": "tgcopy-library-manifest/1",
        "files": [
            {
                "rel_path": "legacy.bin",
                "size": 10,
                "parts": [
                    {
                        "idx": 0,
                        "offset": 0,
                        "length": 10,
                        "message_id": 1,
                        "document_id": 0,
                        "document_size": 0,
                        "remote_account_id": 0,
                    }
                ],
            },
            {
                "rel_path": "identified.bin",
                "size": 10,
                "parts": [
                    {
                        "idx": 0,
                        "offset": 0,
                        "length": 10,
                        "message_id": 2,
                        "channel_id": 777,
                        "document_id": 99,
                        "document_dc_id": 2,
                        "document_size": 10,
                        "remote_account_id": 7,
                    }
                ],
            },
        ],
    }
    parsed = importer.parse_manifest(json.dumps(payload).encode("utf-8"))
    assert parsed.errors == []
    by_path = {item.rel_path: item for item in parsed.files}
    assert by_path["legacy.bin"].parts[0].document_id is None
    identified = by_path["identified.bin"].parts[0]
    assert identified.document_id == 99
    assert identified.document_dc_id == 2
    assert identified.document_size == 10
    assert identified.remote_account_id == 7
    assert identified.channel_id == 777


async def test_verify_file_failure_is_evidence_only(client, tmp_path, monkeypatch):
    library_id, job_id, file_id, account_id = _seed_remote_full(client, tmp_path)
    runtime = SimpleNamespace(account_id=account_id, client=object())
    worker = jobs.LibraryWorker(
        settings=client.app.state.settings,
        db=client.app.state.db,
        runtimes={account_id: runtime},
        streamer=SimpleNamespace(messages=SimpleNamespace()),
        cache=None,
    )

    async def boom(*args, **kwargs):
        raise RuntimeError("remote content hash mismatch")

    monkeypatch.setattr(worker, "_inspect_file", boom)

    async def run():
        async with client.app.state.db.read() as session:
            library = await session.get(Library, library_id)
            await session.get(LibraryJob, job_id)
            row = await session.get(LibraryFile, file_id)
        before = (row.status, row.attempts, row.next_attempt_at)
        await worker._verify_file(row, library, tmp_path / "a.bin", job_id)
        async with client.app.state.db.read() as session:
            after = await session.get(LibraryFile, file_id)
        return before, (after.status, after.attempts, after.next_attempt_at)

    before, after = await run()
    assert after == before
    async with client.app.state.db.read() as session:
        check = (
            await session.execute(
                LibraryFileCheck.__table__.select().where(LibraryFileCheck.job_id == job_id)
            )
        ).first()
    assert check is not None
    assert check.result == LIB_CHECK_FAILED
    assert check.error_category == "integrity"
    assert check.identity_state == ""


def test_message_cache_never_reuses_an_empty_legacy_identity():
    class Client:
        def __init__(self):
            self.calls = 0
            self.document_id = 100

        async def get_messages(self, peer, ids):
            self.calls += 1
            return SimpleNamespace(
                id=int(ids),
                peer_id=types.PeerChannel(777001),
                chat_id=-1000000000777001,
                document=SimpleNamespace(id=self.document_id, size=10),
            )

    client = Client()
    cache = MessageCache()
    runtime = SimpleNamespace(client=client)
    library = SimpleNamespace(id=1, account_id=1, channel_id=777001, channel_access_hash=1)

    async def read():
        first = await cache.get(
            runtime,
            library,
            10,
            version="v",
            channel_id=777001,
            document_id="",
            document_size=10,
        )
        client.document_id = 200
        second = await cache.get(
            runtime,
            library,
            10,
            version="v",
            channel_id=777001,
            document_id="",
            document_size=10,
        )
        return first, second

    first, second = asyncio.run(read())
    assert first.document.id == 100
    assert second.document.id == 200
    assert client.calls == 2


async def test_remote_full_rejects_an_import_claim_as_a_trusted_hash(client, tmp_path):
    library_id, job_id, file_id, account_id = _seed_remote_full(client, tmp_path)

    async def mark_import():
        async with client.app.state.db.write() as session:
            row = await session.get(LibraryFile, file_id)
            row.hash_provenance = "import_claim_unverified"

    client.portal.call(mark_import)

    class Messages:
        async def get(self, runtime, library, message_id, **kwargs):
            return SimpleNamespace(
                id=10,
                peer_id=types.PeerChannel(777553),
                chat_id=-1000000000777553,
                document=SimpleNamespace(id=555, size=10),
            )

    class Streamer:
        messages = Messages()

        async def hash_range(self, *args, **kwargs):
            raise AssertionError("an unverified import must not be read as trusted bytes")

    runtime = SimpleNamespace(account_id=account_id, client=object())
    worker = jobs.LibraryWorker(
        settings=client.app.state.settings,
        db=client.app.state.db,
        runtimes={account_id: runtime},
        streamer=Streamer(),
        cache=None,
    )
    async def run():
        async with client.app.state.db.read() as session:
            library = await session.get(Library, library_id)
            job = await session.get(LibraryJob, job_id)
        await worker._verify_job(job, library, tmp_path)

    await run()
    async with client.app.state.db.read() as session:
        check = (
            await session.execute(
                LibraryFileCheck.__table__.select().where(LibraryFileCheck.job_id == job_id)
            )
        ).first()
        row = await session.get(LibraryFile, file_id)
    assert check is not None
    assert check.result == LIB_CHECK_FAILED
    assert check.error_category == "provenance"
    assert "可信哈希来源" in (check.error_message or "")
    assert row.status == LIB_FILE_DONE
