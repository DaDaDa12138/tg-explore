"""AUD-004/011/013: an upload job is not done until its manifest is on Telegram."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.db.models import (
    LIB_FILE_DONE,
    LIB_JOB_FAILED,
    LIB_JOB_QUEUED,
    Account,
    Destination,
    Library,
    LibraryFile,
    LibraryJob,
)
from app.library import jobs
from app.utils import now
from telethon import types


def _seed(client):
    async def seed():
        async with client.app.state.db.write() as session:
            account = Account(phone="+15550116", status="online")
            session.add(account)
            await session.flush()
            destination = Destination(
                account_id=account.id,
                channel_id=777116,
                access_hash=123456,
                title="Manifest channel",
                can_post=True,
                dismissed=False,
            )
            session.add(destination)
            await session.flush()
            library = Library(
                name="Manifest library",
                account_id=account.id,
                destination_id=destination.id,
                channel_id=777116,
                channel_access_hash=123456,
                channel_title="Manifest channel",
                verify_mode="sample",
            )
            session.add(library)
            await session.flush()
            job = LibraryJob(
                library_id=library.id,
                kind="upload",
                root="/tmp",
                status="running",
                total=1,
            )
            session.add(job)
            await session.flush()
            row = LibraryFile(
                library_id=library.id,
                job_id=job.id,
                rel_path="a.mkv",
                name="a.mkv",
                ext="mkv",
                media_kind="video",
                size=1,
                mtime_ns=1,
                status=LIB_FILE_DONE,
                part_count=0,
                parts_json=[],
            )
            session.add(row)
            await session.flush()
            return library.id, job.id, account.id

    return client.portal.call(seed)


def _worker(client, runtimes=None):
    return jobs.LibraryWorker(
        settings=client.app.state.settings,
        db=client.app.state.db,
        runtimes=runtimes or {},
        streamer=None,
        cache=None,
    )


async def _job(client, job_id: int) -> LibraryJob:
    async with client.app.state.db.read() as session:
        return await session.get(LibraryJob, job_id)


async def test_existing_manifest_message_is_not_sent_twice(client):
    library_id, job_id, _ = _seed(client)
    worker = _worker(client)

    async def mark():
        async with client.app.state.db.write() as session:
            job = await session.get(LibraryJob, job_id)
            job.manifest_message_id = 999
            job.manifest_state = "pending"

    client.portal.call(mark)
    assert await worker._write_manifest(job_id, library_id, __import__("pathlib").Path("/tmp")) is True
    job = await _job(client, job_id)
    assert job.manifest_state == "sent"


async def test_failed_manifest_requeues_then_fails(client):
    library_id, job_id, _ = _seed(client)
    worker = _worker(client)

    async def set_attempts(value: int):
        async with client.app.state.db.write() as session:
            job = await session.get(LibraryJob, job_id)
            job.manifest_attempts = value

    client.portal.call(set_attempts, 2)
    assert await worker._write_manifest(job_id, library_id, __import__("pathlib").Path("/tmp")) is False
    job = await _job(client, job_id)
    assert job.manifest_state == "failed"
    assert job.manifest_attempts == 3
    assert "no account is online" in job.error

    await worker._finish_job(job_id)
    job = await _job(client, job_id)
    assert job.status == LIB_JOB_QUEUED
    assert job.next_run_at is not None
    assert (job.next_run_at - now()).total_seconds() > 90
    assert "retrying" in job.error

    client.portal.call(set_attempts, 8)
    await worker._finish_job(job_id)
    job = await _job(client, job_id)
    assert job.status == LIB_JOB_FAILED
    assert "local sources were kept" in job.error


async def test_manifest_send_marks_sent(client):
    library_id, job_id, account_id = _seed(client)

    class Sender:
        async def send_library_document(self, *args, **kwargs):
            return SimpleNamespace(id=555)

    runtime = SimpleNamespace(account_id=account_id, sender=Sender())
    worker = _worker(client, {account_id: runtime})
    assert await worker._write_manifest(job_id, library_id, __import__("pathlib").Path("/tmp")) is True
    job = await _job(client, job_id)
    assert job.manifest_state == "sent"
    assert job.manifest_message_id == 555
    assert job.manifest_attempts == 1


async def test_manifest_retry_reuses_the_same_random_id(client):
    library_id, job_id, account_id = _seed(client)
    seen: list[int] = []

    class Sender:
        async def send_library_document(self, *args, **kwargs):
            seen.append(int(kwargs["random_id"]))
            if len(seen) == 1:
                raise RuntimeError("response lost after send")
            return SimpleNamespace(id=556)

    runtime = SimpleNamespace(account_id=account_id, sender=Sender())
    worker = _worker(client, {account_id: runtime})
    from pathlib import Path

    assert await worker._write_manifest(job_id, library_id, Path("/tmp")) is False
    job = await _job(client, job_id)
    first = int((job.options_json or {})["manifest_random_id"])
    first_payload = job.manifest_payload
    first_digest = job.manifest_sha256
    first_size = job.manifest_size
    first_created = job.manifest_created_at
    first_generation = job.manifest_generation
    first_uuid = job.manifest_uuid
    assert first_payload and first_digest and first_size and first_created
    assert first_generation == 1 and first_uuid
    assert await worker._write_manifest(job_id, library_id, Path("/tmp")) is True
    job = await _job(client, job_id)
    assert int((job.options_json or {})["manifest_random_id"]) == first
    assert job.manifest_payload == first_payload
    assert job.manifest_sha256 == first_digest
    assert job.manifest_size == first_size
    assert job.manifest_created_at == first_created
    assert job.manifest_generation == first_generation
    assert job.manifest_uuid == first_uuid
    assert seen == [first, first], "a retry must not mint a second Telegram message"
    assert job.manifest_message_id == 556


async def test_a_timed_out_manifest_is_unknown_not_failed(client):
    library_id, job_id, account_id = _seed(client)
    client.app.state.settings.library_manifest_send_timeout = 0.01

    class Sender:
        async def send_library_document(self, *args, **kwargs):
            import asyncio

            await asyncio.sleep(1)
            return SimpleNamespace(id=557)

    runtime = SimpleNamespace(account_id=account_id, sender=Sender())
    worker = _worker(client, {account_id: runtime})
    from pathlib import Path

    assert await worker._write_manifest(job_id, library_id, Path("/tmp")) is False
    job = await _job(client, job_id)
    assert job.manifest_state == "unknown"
    assert "timed out" in job.error
    assert job.manifest_message_id is None


class _ReconcileClient:
    def __init__(self, messages, payload):
        self.messages = list(messages)
        self.payload = bytes(payload)
        self.searches = 0

    async def get_messages(self, peer, search=None, limit=20):
        self.searches += 1
        return list(self.messages)

    async def iter_download(self, message, request_size=64 * 1024, limit=None):
        for start in range(0, len(self.payload), int(request_size)):
            yield self.payload[start : start + int(request_size)]


def _candidate(caption: str, size: int, message_id: int = 901):
    return SimpleNamespace(
        id=message_id,
        peer_id=types.PeerChannel(777116),
        message=caption,
        document=SimpleNamespace(id=902, size=size),
    )


async def test_unknown_manifest_is_reconciled_without_a_second_send(client):
    from pathlib import Path

    from app.telegram.send_ack import SendAckUnknownError

    library_id, job_id, account_id = _seed(client)
    sends: list[int] = []

    class Sender:
        async def send_library_document(self, *args, **kwargs):
            sends.append(int(kwargs["random_id"]))
            raise SendAckUnknownError("response lost after send")

    runtime = SimpleNamespace(account_id=account_id, sender=Sender())
    worker = _worker(client, {account_id: runtime})
    assert await worker._write_manifest(job_id, library_id, Path("/tmp")) is False
    job = await _job(client, job_id)
    assert job.manifest_state == "unknown"
    payload = str(job.manifest_payload).encode("utf-8")
    assert len(payload) == job.manifest_size
    random_id = int((job.options_json or {})["manifest_random_id"])
    candidate = _candidate(job.manifest_caption, job.manifest_size)
    runtime.client = _ReconcileClient([candidate], payload)

    assert await worker._write_manifest(job_id, library_id, Path("/tmp")) is True
    job = await _job(client, job_id)
    assert sends == [random_id], "a reconciled manifest must not be sent again"
    assert job.manifest_state == "sent"
    assert job.manifest_message_id == 901
    assert int((job.options_json or {})["manifest_document_id"]) == 902
    assert int((job.options_json or {})["manifest_random_id"]) == random_id
    assert runtime.client.searches == 1


async def test_a_full_manifest_search_page_stays_unknown(client):
    from pathlib import Path

    from app.telegram.send_ack import SendAckUnknownError

    library_id, job_id, account_id = _seed(client)

    class Sender:
        async def send_library_document(self, *args, **kwargs):
            raise SendAckUnknownError("response lost after send")

    runtime = SimpleNamespace(account_id=account_id, sender=Sender())
    worker = _worker(client, {account_id: runtime})
    assert await worker._write_manifest(job_id, library_id, Path("/tmp")) is False
    job = await _job(client, job_id)
    payload = str(job.manifest_payload).encode("utf-8")
    candidates = [
        _candidate(job.manifest_caption, job.manifest_size, message_id=900 + i)
        for i in range(20)
    ]
    runtime.client = _ReconcileClient(candidates, payload)

    with pytest.raises(jobs.RetryLater):
        await worker._write_manifest(job_id, library_id, Path("/tmp"))
    job = await _job(client, job_id)
    assert job.manifest_state == "unknown"
    assert job.manifest_message_id is None


async def test_a_manifest_payload_mismatch_stays_unknown(client):
    from pathlib import Path

    from app.telegram.send_ack import SendAckUnknownError

    library_id, job_id, account_id = _seed(client)

    class Sender:
        async def send_library_document(self, *args, **kwargs):
            raise SendAckUnknownError("response lost after send")

    runtime = SimpleNamespace(account_id=account_id, sender=Sender())
    worker = _worker(client, {account_id: runtime})
    assert await worker._write_manifest(job_id, library_id, Path("/tmp")) is False
    job = await _job(client, job_id)
    payload = bytearray(str(job.manifest_payload).encode("utf-8"))
    payload[0] ^= 1
    candidate = _candidate(job.manifest_caption, job.manifest_size)
    runtime.client = _ReconcileClient([candidate], bytes(payload))

    with pytest.raises(jobs.RetryLater):
        await worker._write_manifest(job_id, library_id, Path("/tmp"))
    job = await _job(client, job_id)
    assert job.manifest_state == "unknown"
    assert job.manifest_message_id is None


def test_legacy_manifest_id_is_exposed_as_recorded_not_none():
    from types import SimpleNamespace

    from app.api.routes_library import _job_out

    row = SimpleNamespace(
        id=1,
        library_id=1,
        kind="upload",
        root="/tmp",
        paths_json=[],
        status="done",
        total=1,
        done=1,
        skipped=0,
        failed=0,
        bytes_total=1,
        bytes_done=1,
        error="",
        started_at=None,
        finished_at=None,
        next_run_at=None,
        manifest_message_id=12345,
        manifest_state="none",
        manifest_attempts=1,
        created_at=None,
    )
    out = _job_out(row)
    assert out["manifest_state"] == "none"
    assert out["manifest_state_effective"] == "legacy_recorded"


def test_a_job_without_a_manifest_still_reports_none():
    from types import SimpleNamespace

    from app.api.routes_library import _job_out

    row = SimpleNamespace(
        id=2,
        library_id=1,
        kind="upload",
        root="/tmp",
        paths_json=[],
        status="failed",
        total=1,
        done=0,
        skipped=0,
        failed=1,
        bytes_total=0,
        bytes_done=0,
        error="manifest failed",
        started_at=None,
        finished_at=None,
        next_run_at=None,
        manifest_message_id=None,
        manifest_state="none",
        manifest_attempts=1,
        created_at=None,
    )
    out = _job_out(row)
    assert out["manifest_state_effective"] == "none"


def test_job_source_ids_are_read_from_options_without_backfilling():
    from types import SimpleNamespace

    from app.api.routes_library import _job_out

    row = SimpleNamespace(
        id=3,
        library_id=1,
        kind="upload",
        root="/tmp",
        paths_json=[],
        options_json={"source": "watch", "source_id": 7, "watch_source_id": 8},
        status="done",
        total=1,
        done=1,
        skipped=0,
        failed=0,
        bytes_total=1,
        bytes_done=1,
        error="",
        started_at=None,
        finished_at=None,
        next_run_at=None,
        manifest_message_id=None,
        manifest_state="none",
        manifest_attempts=0,
        created_at=None,
    )
    out = _job_out(row)
    assert out["source_id"] == 7
    assert out["watch_source_id"] == 8
    assert _job_out(SimpleNamespace(**{**row.__dict__, "options_json": None}))["source_id"] is None


async def test_manifest_payload_does_not_expose_host_root(client):
    import json
    from pathlib import Path

    library_id, job_id, account_id = _seed(client)
    captured: list[str] = []

    class Sender:
        async def send_library_document(self, *args, **kwargs):
            captured.append(str(args[1]))
            return SimpleNamespace(id=558)

    runtime = SimpleNamespace(account_id=account_id, sender=Sender())
    worker = _worker(client, {account_id: runtime})
    assert await worker._write_manifest(job_id, library_id, Path("/tmp")) is True
    assert captured
    payload = json.loads(Path(captured[0]).read_text(encoding="utf-8"))
    assert "root" not in payload
    assert payload["files"][0]["rel_path"] == "a.mkv"
    Path(captured[0]).unlink(missing_ok=True)


async def test_manifest_download_is_bounded_and_rejects_short_read(client):
    import pytest

    worker = _worker(client)

    class Client:
        def __init__(self, chunks):
            self.chunks = chunks

        async def iter_download(self, message, **kwargs):
            for chunk in self.chunks:
                yield chunk

    with pytest.raises(ValueError):
        await worker._download_manifest_bounded(Client([b"x" * 10]), object(), 20, 30)
    with pytest.raises(ValueError):
        await worker._download_manifest_bounded(Client([b"x" * 6]), object(), 5, 5)
    assert await worker._download_manifest_bounded(Client([b"abc", b"de"]), object(), 5, 5) == b"abcde"


async def test_manifest_content_change_creates_a_new_generation(client):
    library_id, job_id, account_id = _seed(client)
    worker = _worker(client)
    from pathlib import Path

    # No runtime: the first attempt persists generation 1, then fails.
    assert await worker._write_manifest(job_id, library_id, Path("/tmp")) is False
    job = await _job(client, job_id)
    first_generation = job.manifest_generation
    first_payload = job.manifest_payload
    first_uuid = job.manifest_uuid
    first_random = int((job.options_json or {})["manifest_random_id"])

    async def change_source():
        async with client.app.state.db.write() as session:
            row = await session.get(LibraryFile, 1)
            row.size = 2

    client.portal.call(change_source)

    class Sender:
        async def send_library_document(self, *args, **kwargs):
            return SimpleNamespace(id=558)

    runtime = SimpleNamespace(account_id=account_id, sender=Sender())
    worker = _worker(client, {account_id: runtime})
    assert await worker._write_manifest(job_id, library_id, Path("/tmp")) is True
    job = await _job(client, job_id)
    assert job.manifest_generation == first_generation + 1
    assert job.manifest_payload != first_payload
    assert job.manifest_uuid != first_uuid
    assert int((job.options_json or {})["manifest_random_id"]) != first_random
    assert job.manifest_message_id == 558


async def test_manifest_generations_are_immutable_and_old_unknown_is_kept(client):
    from pathlib import Path

    from app.db.models import LibraryFileVersion, LibraryManifestGeneration
    from app.telegram.send_ack import SendAckUnknownError
    from sqlalchemy import select

    library_id, job_id, account_id = _seed(client)

    class Sender:
        def __init__(self):
            self.calls = 0

        async def send_library_document(self, *args, **kwargs):
            self.calls += 1
            if self.calls == 1:
                raise SendAckUnknownError("response lost after send")
            return SimpleNamespace(id=700, document=SimpleNamespace(id=701))

    runtime = SimpleNamespace(account_id=account_id, sender=Sender())
    worker = _worker(client, {account_id: runtime})
    assert await worker._write_manifest(job_id, library_id, Path("/tmp")) is False
    async with client.app.state.db.read() as session:
        job = await session.get(LibraryJob, job_id)
        first_generation = int(job.manifest_generation)
        first_uuid = str(job.manifest_uuid)
        first_payload = str(job.manifest_payload)
        first_random = int(job.manifest_random_id)
        old = (
            await session.execute(
                select(LibraryManifestGeneration).where(
                    LibraryManifestGeneration.job_id == job_id,
                    LibraryManifestGeneration.generation == first_generation,
                )
            )
        ).scalars().one()
        assert old.state == "unknown"
        assert old.uuid == first_uuid

        row = (
            await session.execute(
                select(LibraryFile).where(LibraryFile.job_id == job_id)
            )
        ).scalars().one()
        row.size = 2
        row.version_uuid = "v2"
        session.add(
            LibraryFileVersion(
                file_id=row.id,
                version_uuid="v2",
                size=2,
                mtime_ns=1,
                sha256="",
                hash_provenance="absent",
                state="staging",
            )
        )
        await session.commit()

    assert await worker._write_manifest(job_id, library_id, Path("/tmp")) is True
    async with client.app.state.db.read() as session:
        job = await session.get(LibraryJob, job_id)
        assert int(job.manifest_generation) == first_generation + 1
        assert job.manifest_state == "sent"
        rows = list(
            (
                await session.execute(
                    select(LibraryManifestGeneration)
                    .where(LibraryManifestGeneration.job_id == job_id)
                    .order_by(LibraryManifestGeneration.generation)
                )
            ).scalars().all()
        )
        assert [int(row.generation) for row in rows] == [first_generation, first_generation + 1]
        assert rows[0].uuid == first_uuid
        assert rows[0].payload == first_payload
        assert int(rows[0].random_id) == first_random
        assert rows[0].state == "unknown"
        assert rows[1].state == "sent"
        assert rows[1].message_id == 700

    with pytest.raises(RuntimeError, match="immutable"):
        await worker._manifest_generation(
            job_id,
            first_generation,
            payload="tampered",
        )
