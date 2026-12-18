"""055: immutable file versions keep the current pointer readable."""

from __future__ import annotations

from types import SimpleNamespace

import pytest
from app.db.models import (
    LIB_FILE_DONE,
    LIB_JOB_QUEUED,
    Account,
    Library,
    LibraryFile,
    LibraryFileVersion,
    LibraryJob,
    LibraryPart,
    LibraryWatchSource,
)
from app.library import jobs, scanner, stream
from sqlalchemy import select


async def _seed(db, tmp_path):
    async with db.write() as session:
        account = Account(phone="+100055")
        session.add(account)
        await session.flush()
        library = Library(
            name="lib",
            account_id=account.id,
            channel_id=777001,
            root=str(tmp_path),
            verify_mode="sample",
        )
        session.add(library)
        await session.flush()
        job = LibraryJob(library_id=library.id, kind="upload", status="done", total=1, done=1)
        session.add(job)
        await session.flush()
        row = LibraryFile(
            library_id=library.id,
            job_id=job.id,
            rel_path="Movies/a.mp4",
            name="a.mp4",
            size=10,
            mtime_ns=100,
            sha256="a" * 64,
            hash_provenance="original_local_bound",
            version_uuid="v1",
            status=LIB_FILE_DONE,
            parts_json=[
                {"idx": 0, "offset": 0, "length": 10, "message_id": 100, "channel_id": 777001}
            ],
        )
        session.add(row)
        await session.flush()
        session.add(
            LibraryFileVersion(
                file_id=row.id,
                version_uuid="v1",
                job_id=job.id,
                size=10,
                mtime_ns=100,
                sha256="a" * 64,
                hash_provenance="original_local_bound",
                state="current",
            )
        )
        session.add(
            LibraryFileVersion(
                file_id=row.id,
                version_uuid="v2",
                job_id=job.id,
                size=20,
                mtime_ns=200,
                sha256="b" * 64,
                hash_provenance="original_local_bound",
                state="staging",
            )
        )
        session.add(
            LibraryPart(
                file_id=row.id,
                version_uuid="v1",
                idx=0,
                offset=0,
                length=10,
                message_id=100,
                channel_id=777001,
                document_id=11,
                document_size=10,
                remote_account_id=account.id,
                status="sent",
            )
        )
        session.add(
            LibraryPart(
                file_id=row.id,
                version_uuid="v2",
                idx=0,
                offset=0,
                length=20,
                message_id=200,
                channel_id=777001,
                document_id=22,
                document_size=20,
                remote_account_id=account.id,
                status="sent",
            )
        )
        await session.commit()
        return row.id, library.id, job.id


def _worker(db):
    return jobs.LibraryWorker(
        settings=SimpleNamespace(),
        db=db,
        runtimes=None,
        streamer=None,
        cache=None,
    )


async def test_candidate_parts_do_not_leak_into_the_current_reader(db, tmp_path):
    row_id, _, _ = await _seed(db, tmp_path)
    async with db.read() as session:
        row = await session.get(LibraryFile, row_id)
        parts = list(
            (
                await session.execute(
                    select(LibraryPart).where(LibraryPart.file_id == row.id)
                )
            ).scalars().all()
        )
        current = await stream.load_parts(db, row)
    assert [part["message_id"] for part in current] == [100]
    assert [part.message_id for part in jobs._parts_for_version(row, parts)] == [100]
    projected = jobs._manifest_files_projection([row], parts)
    assert projected[0]["parts"][0]["message_id"] == 100
    assert "status" not in projected[0]["parts"][0]


async def test_publish_switches_the_pointer_and_keeps_the_old_version_readable(db, tmp_path):
    row_id, _, job_id = await _seed(db, tmp_path)
    worker = _worker(db)
    await worker._publish_file_version(row_id, "v2", job_id=job_id)
    async with db.read() as session:
        row = await session.get(LibraryFile, row_id)
        versions = list(
            (
                await session.execute(
                    select(LibraryFileVersion).where(
                        LibraryFileVersion.file_id == row_id
                    )
                )
            ).scalars().all()
        )
        current = await stream.load_parts(db, row)
    assert row.version_uuid == "v2"
    assert row.size == 20
    assert [part["message_id"] for part in current] == [200]
    states = {version.version_uuid: version.state for version in versions}
    assert states == {"v1": "superseded", "v2": "current"}


async def test_published_version_cannot_be_reopened_as_staging(db, tmp_path):
    row_id, _, _ = await _seed(db, tmp_path)
    worker = _worker(db)
    with pytest.raises(RuntimeError, match="is immutable"):
        await worker._touch_file_version(row_id, "v1", state="staging", size=99)


async def test_watch_changed_source_does_not_overwrite_the_current_row(db, tmp_path):
    row_id, library_id, old_job_id = await _seed(db, tmp_path)
    source_dir = tmp_path / "source"
    (source_dir / "Movies").mkdir(parents=True)
    changed = source_dir / "Movies" / "a.mp4"
    changed.write_bytes(b"x" * 20)
    st = changed.stat()
    async with db.write() as session:
        library = await session.get(Library, library_id)
        source = LibraryWatchSource(
            library_id=library_id,
            path=str(source_dir),
            enabled=True,
            delete_after_upload=True,
            completion_mode="settle",
        )
        session.add(source)
        await session.flush()
        row = await session.get(LibraryFile, row_id)
        row.watch_source_id = source.id
        row.source_path = str(changed)
        await session.commit()
        source_id = source.id
    async with db.read() as session:
        library = await session.get(Library, library_id)
        source = await session.get(LibraryWatchSource, source_id)
    item = scanner.ScanItem(
        rel_path="Movies/a.mp4",
        abs_path=changed,
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        ext="mp4",
        media_kind="video",
        ino=st.st_ino,
        dev=st.st_dev,
        ctime_ns=st.st_ctime_ns,
    )
    worker = _worker(db)
    paths = await worker._queue_watch_items(library, source, [(item, "Movies/a.mp4")])
    assert paths == ["Movies/a.mp4"]
    async with db.read() as session:
        row = await session.get(LibraryFile, row_id)
        job = await session.get(LibraryJob, row.job_id)
    assert row.status == LIB_FILE_DONE
    assert row.version_uuid == "v1"
    assert row.size == 10
    assert row.mtime_ns == 100
    assert job is not None and job.status == LIB_JOB_QUEUED and job.id != old_job_id
    assert [part["message_id"] for part in await stream.load_parts(db, row)] == [100]


async def test_active_job_is_not_rewritten_by_a_watch_tick(db, tmp_path):
    row_id, library_id, _ = await _seed(db, tmp_path)
    source_dir = tmp_path / "source"
    (source_dir / "Movies").mkdir(parents=True)
    changed = source_dir / "Movies" / "a.mp4"
    changed.write_bytes(b"x" * 20)
    st = changed.stat()
    async with db.write() as session:
        library = await session.get(Library, library_id)
        source = LibraryWatchSource(
            library_id=library_id,
            path=str(source_dir),
            enabled=True,
            delete_after_upload=True,
            completion_mode="settle",
        )
        session.add(source)
        await session.flush()
        active = LibraryJob(
            library_id=library_id,
            kind="upload",
            status=LIB_JOB_QUEUED,
            total=1,
        )
        session.add(active)
        await session.flush()
        row = await session.get(LibraryFile, row_id)
        row.watch_source_id = source.id
        row.source_path = str(changed)
        row.job_id = active.id
        await session.commit()
        source_id = source.id
        active_id = active.id
    async with db.read() as session:
        library = await session.get(Library, library_id)
        source = await session.get(LibraryWatchSource, source_id)
    item = scanner.ScanItem(
        rel_path="Movies/a.mp4",
        abs_path=changed,
        size=st.st_size,
        mtime_ns=st.st_mtime_ns,
        ext="mp4",
        media_kind="video",
        ino=st.st_ino,
        dev=st.st_dev,
        ctime_ns=st.st_ctime_ns,
    )
    worker = _worker(db)
    paths = await worker._queue_watch_items(library, source, [(item, "Movies/a.mp4")])
    assert paths == []
    async with db.read() as session:
        row = await session.get(LibraryFile, row_id)
    assert row.job_id == active_id
    assert row.version_uuid == "v1"
    assert row.status == LIB_FILE_DONE


def test_webdav_range_reads_the_current_version_not_a_failed_candidate(client, admin):
    async def add_file():
        async with client.app.state.db.write() as session:
            account = Account(phone="+100056")
            session.add(account)
            await session.flush()
            library = Library(
                name="webdav-versioned",
                account_id=account.id,
                channel_id=777002,
                root="/tmp/versioned",
                verify_mode="sample",
                dav_enabled=True,
            )
            session.add(library)
            await session.flush()
            job = LibraryJob(library_id=library.id, kind="upload", status="done", total=1, done=1)
            session.add(job)
            await session.flush()
            row = LibraryFile(
                library_id=library.id,
                job_id=job.id,
                rel_path="movie.mp4",
                name="movie.mp4",
                media_kind="video",
                size=6,
                sha256="a" * 64,
                hash_provenance="original_local_bound",
                version_uuid="v1",
                status=LIB_FILE_DONE,
                part_count=1,
                mime="video/mp4",
                parts_json=[{"idx": 0, "offset": 0, "length": 6, "message_id": 100, "channel_id": 777002}],
            )
            session.add(row)
            await session.flush()
            session.add(
                LibraryFileVersion(
                    file_id=row.id,
                    version_uuid="v1",
                    job_id=job.id,
                    size=6,
                    sha256="a" * 64,
                    hash_provenance="original_local_bound",
                    state="current",
                )
            )
            session.add(
                LibraryFileVersion(
                    file_id=row.id,
                    version_uuid="v2",
                    job_id=job.id,
                    size=9,
                    sha256="b" * 64,
                    hash_provenance="original_local_bound",
                    state="failed",
                )
            )
            for version_uuid, message_id, document_id, length in (
                ("v1", 100, 11, 6),
                ("v2", 200, 22, 9),
            ):
                session.add(
                    LibraryPart(
                        file_id=row.id,
                        version_uuid=version_uuid,
                        idx=0,
                        offset=0,
                        length=length,
                        message_id=message_id,
                        channel_id=777002,
                        document_id=document_id,
                        document_size=length,
                        remote_account_id=account.id,
                        status="sent",
                    )
                )
            await session.commit()
            return library.id

    library_id = client.portal.call(add_file)
    token = client.post(
        f"/api/library/libraries/{library_id}/token", headers={"x-csrf-token": admin}
    ).json()["token"]
    seen: list[str] = []

    async def fake_range(library, file_row, start, length):
        seen.append(str(file_row.version_uuid))
        yield b"v1data"[start : start + length]

    client.app.state.library_streamer.iter_range = fake_range
    auth = ("dav", token)
    full = client.get(f"/dav/{library_id}/movie.mp4", auth=auth)
    assert full.status_code == 200, full.text
    assert full.content == b"v1data"
    assert full.headers["etag"]
    part = client.get(
        f"/dav/{library_id}/movie.mp4", headers={"Range": "bytes=2-4"}, auth=auth
    )
    assert part.status_code == 206, part.text
    assert part.content == b"dat"
    assert part.headers["content-range"] == "bytes 2-4/6"
    assert seen and set(seen) == {"v1"}


async def test_failed_candidate_keeps_the_current_version_readable(db, tmp_path):
    row_id, _, _ = await _seed(db, tmp_path)
    worker = _worker(db)
    await worker._fail_file(row_id, "candidate verification failed", version_uuid="v2")
    async with db.read() as session:
        row = await session.get(LibraryFile, row_id)
        versions = {
            version.version_uuid: version.state
            for version in (
                await session.execute(
                    select(LibraryFileVersion).where(LibraryFileVersion.file_id == row_id)
                )
            ).scalars().all()
        }
        current = await stream.load_parts(db, row)
    assert row.status == LIB_FILE_DONE
    assert row.version_uuid == "v1"
    assert row.size == 10
    assert row.cleanup_state == "retained"
    assert versions == {"v1": "current", "v2": "failed"}
    assert [part["message_id"] for part in current] == [100]
