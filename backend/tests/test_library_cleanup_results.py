"""AUD-009 / AUD-004: cleanup reports what happened and runs after the manifest."""

from __future__ import annotations

import functools
import hashlib
import json
import os
import struct
import uuid
from datetime import timedelta
from pathlib import Path

from app.db.models import (
    LIB_FILE_DONE,
    LIB_JOB_DONE,
    LIB_JOB_QUEUED,
    Account,
    Destination,
    Library,
    LibraryFile,
    LibraryFileCheck,
    LibraryFileVersion,
    LibraryJob,
    LibraryManifestGeneration,
    LibraryPart,
    LibraryQuarantineIntent,
    LibrarySourceCleanup,
    LibraryWatchSource,
)
from app.library import jobs, uploader, verification
from app.library.source_roles import source_category
from app.utils import now
from sqlalchemy import select


def _seed_library(client) -> int:
    async def seed():
        async with client.app.state.db.write() as session:
            account = Account(phone="+15550009", status="online")
            session.add(account)
            await session.flush()
            destination = Destination(
                account_id=account.id,
                channel_id=777009,
                access_hash=123456,
                title="Cleanup channel",
                can_post=True,
                dismissed=False,
            )
            session.add(destination)
            await session.flush()
            library = Library(
                name="Cleanup library",
                account_id=account.id,
                destination_id=destination.id,
                channel_id=777009,
                channel_access_hash=123456,
                channel_title="Cleanup channel",
                verify_mode="sample",
            )
            session.add(library)
            await session.flush()
            return library.id

    return client.portal.call(seed)


def _worker(client) -> jobs.LibraryWorker:
    return jobs.LibraryWorker(
        settings=client.app.state.settings,
        db=client.app.state.db,
        runtimes=None,
        streamer=None,
        cache=None,
    )


def _claim(path: Path) -> None:
    stat = path.stat()
    path.with_name(path.name + ".tgcopy-done").write_text(
        json.dumps({"size": stat.st_size, "mtime_ns": stat.st_mtime_ns})
    )


def _mp4_without_moov(path: Path, size: int = 200 * 1024) -> None:
    """A truncated MP4: ftyp header, then zero padding, no moov/mdat."""
    payload = bytearray(size)
    struct.pack_into(">I", payload, 0, 32)
    payload[4:8] = b"ftyp"
    payload[8:12] = b"isom"
    path.write_bytes(bytes(payload))


async def _add_file(
    client,
    library_id: int,
    source_root: Path,
    name: str,
    *,
    delete_after_upload=True,
    completion_mode="settle",
    job_id=None,
    with_evidence=True,
):
    async def add():
        row_job_id = job_id
        async with client.app.state.db.write() as session:
            library = await session.get(Library, library_id)
            await session.get(Account, library.account_id)
            source = LibraryWatchSource(
                library_id=library_id,
                path=str(source_root),
                label="Cleanup",
                target_prefix="Movies",
                include_mode="all",
                recursive=True,
                delete_after_upload=delete_after_upload,
                completion_mode=completion_mode,
                settle_seconds=0,
                enabled=True,
                last_error="",
            )
            session.add(source)
            await session.flush()
            path = source_root / name
            stat = path.stat()
            size = int(stat.st_size)
            digest = hashlib.sha256(path.read_bytes()).hexdigest()
            version_uuid = uuid.uuid4().hex
            row = LibraryFile(
                library_id=library_id,
                watch_source_id=source.id,
                rel_path=f"Movies/{name}",
                name=name,
                ext=path.suffix.lstrip("."),
                media_kind="video",
                size=size,
                mtime_ns=int(stat.st_mtime_ns),
                sha256=digest,
                hash_provenance="original_local_bound",
                version_uuid=version_uuid,
                status=LIB_FILE_DONE,
                job_id=row_job_id,
                part_count=1 if with_evidence else 0,
                message_ids=[123] if with_evidence else [],
                parts_json=[],
                source_path=str(path),
                source_ino=int(stat.st_ino),
                source_dev=int(stat.st_dev),
                mime="video/mp4",
            )
            session.add(row)
            await session.flush()
            if not with_evidence:
                if row_job_id is None:
                    stamp = jobs.now()
                    job = LibraryJob(
                        library_id=library_id,
                        kind="upload",
                        root=str(source_root),
                        status=LIB_JOB_DONE,
                        total=1,
                        done=1,
                        created_at=stamp,
                        updated_at=stamp,
                    )
                    session.add(job)
                    await session.flush()
                    row.job_id = job.id
                return row.id, source.id
            part = LibraryPart(
                file_id=row.id,
                idx=0,
                offset=0,
                length=size,
                message_id=123,
                channel_id=int(library.channel_id),
                document_id=901,
                document_size=size,
                remote_account_id=int(library.account_id),
                send_random_id=123,
                status="verified",
            )
            session.add(part)
            await session.flush()
            row.parts_json = [
                {
                    "idx": 0,
                    "offset": 0,
                    "length": size,
                    "message_id": 123,
                    "channel_id": int(library.channel_id),
                    "document_id": 901,
                    "document_size": size,
                    "remote_account_id": int(library.account_id),
                    "status": "verified",
                }
            ]
            created_job = row_job_id is None
            if created_job:
                stamp = jobs.now()
                job = LibraryJob(
                    library_id=library_id,
                    kind="upload",
                    root=str(source_root),
                    status=LIB_JOB_DONE,
                    total=1,
                    done=1,
                    created_at=stamp,
                    updated_at=stamp,
                )
                session.add(job)
                await session.flush()
                row.job_id = job.id
            else:
                job = await session.get(LibraryJob, row_job_id)
            # Only a job that already publishes its manifest gets cleanup
            # evidence; the queued-manifest test explicitly publishes later.
            if job is not None and (created_job or job.manifest_state == "sent"):
                await _publish_cleanup_evidence(session, job, library, row, part)
            return row.id, source.id

    return await add()


async def _publish_cleanup_evidence(session, job, library, row, part):
    """Attach the exact version/check/manifest evidence a cleanup gate needs."""
    version = uploader.file_version(int(row.size), int(row.mtime_ns))
    layout = verification.layout_hash(
        row.id, version, int(library.account_id), int(library.channel_id or 0), [part]
    )
    check = LibraryFileCheck(
        file_id=row.id,
        library_id=library.id,
        job_id=job.id,
        account_id=int(library.account_id),
        channel_id=int(library.channel_id or 0),
        file_version=version,
        layout_hash=layout,
        layout_version=jobs.CLEANUP_LAYOUT_VERSION,
        version_uuid=str(row.version_uuid),
        mode="sample",
        result="ok",
        identity_state="confirmed",
        observed_document_ids=[901],
        hash_source="local_source_vs_remote",
        bytes_checked=int(row.size),
        content_sha256="",
        hash_provenance="original_local_bound",
        source_size=int(row.size),
        source_mtime_ns=int(row.mtime_ns),
        source_ino=int(row.source_ino or 0),
        source_dev=int(row.source_dev or 0),
        finished_at=jobs.now(),
    )
    session.add(check)
    session.add(
        LibraryFileVersion(
            file_id=row.id,
            version_uuid=str(row.version_uuid),
            job_id=int(job.id),
            size=int(row.size),
            mtime_ns=int(row.mtime_ns),
            sha256=str(row.sha256 or ""),
            hash_provenance=str(row.hash_provenance or "legacy_unknown"),
            parts_json=row.parts_json,
            state="current",
        )
    )
    source = await session.get(LibraryWatchSource, row.watch_source_id)
    if source is not None:
        role = source_category(
            str(source.path or ""), str(source.label or ""), str(source.target_prefix or "")
        )
        job.options_json = {
            **(job.options_json or {}),
            "source": "watch",
            "ephemeral": True,
            "source_id": int(source.id),
            "watch_source_id": int(source.id),
            "source_snapshot": {"id": int(source.id), "role": role},
            "cleanup_policy": {
                "delete_after_upload": bool(source.delete_after_upload),
                "completion_mode": str(source.completion_mode or "settle"),
                "watch_source_id": int(source.id),
                "verify_mode": str(library.verify_mode or ""),
                "captured_at": 1,
            },
        }
    else:
        job.options_json = {
            **(job.options_json or {}),
            "source": "webdav",
            "ephemeral": True,
            "cleanup_policy": {
                "delete_after_upload": True,
                "verify_mode": str(library.verify_mode or ""),
                "captured_at": 1,
            },
        }
    manifest_uuid = uuid.uuid4().hex
    files = [
        {
            "rel_path": row.rel_path,
            "size": int(row.size),
            "sha256": row.sha256,
            "hash_provenance": str(row.hash_provenance or "legacy_unknown"),
            "version_uuid": str(row.version_uuid),
            "mime": row.mime,
            "part_count": 1,
            "parts": [
                {
                    "idx": 0,
                    "offset": 0,
                    "length": int(row.size),
                    "message_id": 123,
                    "channel_id": int(library.channel_id or 0),
                    "document_id": 901,
                    "document_dc_id": 0,
                    "document_size": int(row.size),
                    "remote_account_id": int(library.account_id),
                }
            ],
        }
    ]
    source_hash = jobs._manifest_source_hash(library, [row], [part])
    created_at = jobs.now()
    payload = {
        "format": "tgcopy-library-manifest/1",
        "library_id": int(library.id),
        "library_name": library.name,
        "job_id": int(job.id),
        "manifest_uuid": manifest_uuid,
        "generation": 1,
        "created_at": jobs.utc_iso(created_at),
        "files": files,
    }
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    job.manifest_payload = text
    job.manifest_sha256 = digest
    job.manifest_size = len(text.encode("utf-8"))
    job.manifest_created_at = created_at
    job.manifest_random_id = 42
    job.manifest_generation = 1
    job.manifest_source_hash = source_hash
    job.manifest_uuid = manifest_uuid
    job.manifest_caption = f"tgcopy manifest {library.name} job {job.id} {manifest_uuid[:12]}"
    job.manifest_state = "sent"
    job.manifest_message_id = 900123
    job.options_json = {
        **(job.options_json or {}),
        "manifest_random_id": 42,
        "manifest_document_id": 67890,
        "manifest_peer_id": int(library.channel_id or 0),
        "manifest_document_dc_id": 2,
        "manifest_document_size": len(text.encode("utf-8")),
    }
    existing_ledger = await session.scalar(
        select(LibraryManifestGeneration).where(
            LibraryManifestGeneration.job_id == job.id,
            LibraryManifestGeneration.generation == 1,
        )
    )
    if existing_ledger is None:
        session.add(
            LibraryManifestGeneration(
                job_id=job.id,
                generation=1,
                uuid=manifest_uuid,
                payload=text,
                sha256=digest,
                size=len(text.encode("utf-8")),
                source_hash=source_hash,
                manifest_created_at=created_at,
                state="sent",
                random_id=42,
                message_id=900123,
                document_id=67890,
                peer_id=int(library.channel_id or 0),
                document_dc_id=2,
                document_size=len(text.encode("utf-8")),
            )
        )
    await session.flush()


async def _load(client, row_id: int):
    async with client.app.state.db.read() as session:
        return await session.get(LibraryFile, row_id)


async def test_cleanup_source_waits_for_a_sent_manifest(client, tmp_path):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "movie.mkv"
    target.write_bytes(b"payload")

    async def add_job():
        async with client.app.state.db.write() as session:
            stamp = jobs.now()
            job = LibraryJob(
                library_id=library_id,
                kind="upload",
                root=str(source_root),
                status=LIB_JOB_QUEUED,
                total=1,
                created_at=stamp,
                updated_at=stamp,
            )
            session.add(job)
            await session.flush()
            return job.id

    job_id = client.portal.call(add_job)
    row_id, source_id = await _add_file(
        client, library_id, source_root, "movie.mkv", job_id=job_id
    )
    _claim(target)
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        source = await session.get(LibraryWatchSource, source_id)
    await worker._cleanup_source(source)
    assert target.exists(), "cleanup must wait for the job manifest"

    async def mark_sent():
        async with client.app.state.db.write() as session:
            job = await session.get(LibraryJob, job_id)
            row = await session.get(LibraryFile, row_id)
            part = (
                await session.execute(
                    select(LibraryPart).where(LibraryPart.file_id == row_id)
                )
            ).scalars().one()
            job.status = LIB_JOB_DONE
            job.manifest_state = "sent"
            await _publish_cleanup_evidence(
                session, job, await session.get(Library, library_id), row, part
            )

    client.portal.call(mark_sent)
    await worker._cleanup_source(source)
    assert not target.exists(), "sent manifest releases the retry cleanup"
    row = await _load(client, row_id)
    assert row.source_deleted_at is not None


async def test_cleanup_reports_changed_source_and_keeps_it(client, tmp_path):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "movie.mkv"
    target.write_bytes(b"new" * 100)
    row_id, _ = await _add_file(client, library_id, source_root, "movie.mkv")
    target.write_bytes(b"rewritten by amane" * 100)  # size changed after upload
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "changed"
    assert target.exists()
    row = await _load(client, row_id)
    assert "refusing to delete" in (row.cleanup_error or "")


async def test_cleanup_keeps_a_source_with_an_open_writer(client, tmp_path, monkeypatch):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "movie.mkv"
    target.write_bytes(b"payload")
    row_id, _ = await _add_file(client, library_id, source_root, "movie.mkv")
    _claim(target)
    worker = _worker(client)
    monkeypatch.setattr("app.library.jobs.open_for_write", lambda path: True)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "busy"
    assert target.exists(), "a producer that still writes must keep its source"
    row = await _load(client, row_id)
    assert "open writer" in (row.cleanup_error or "")


async def test_cleanup_reports_truncated_video_and_keeps_it(client, tmp_path):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "movie.mp4"
    _mp4_without_moov(target)
    row_id, _ = await _add_file(client, library_id, source_root, "movie.mp4")
    _claim(target)
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "integrity"
    assert target.exists(), "a video that fails the container gate must survive cleanup"
    row = await _load(client, row_id)
    assert (row.cleanup_error or "").startswith("integrity:")


async def test_cleanup_reports_deleted_then_already_missing(client, tmp_path):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "movie.mkv"
    target.write_bytes(b"payload")
    row_id, _ = await _add_file(client, library_id, source_root, "movie.mkv")
    _claim(target)
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "deleted"
    assert not target.exists()
    row = await _load(client, row_id)
    assert row.source_deleted_at is not None
    assert row.cleanup_error == ""
    # A second pass over the same row must not claim another deletion.
    assert await worker._delete_watch_source(row, source) == "already_missing"


async def test_cleanup_keeps_an_unproven_source(client, tmp_path):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "movie.mkv"
    target.write_bytes(b"payload")
    row_id, _ = await _add_file(client, library_id, source_root, "movie.mkv")
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "unproven"
    assert target.exists()
    row = await _load(client, row_id)
    assert "completion not proven" in (row.cleanup_error or "")


async def test_atomic_source_is_deleted_without_a_claim(client, tmp_path):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "movie.mkv"
    target.write_bytes(b"payload")
    row_id, _ = await _add_file(
        client, library_id, source_root, "movie.mkv", completion_mode="atomic"
    )
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "deleted"
    assert not target.exists()
    row = await _load(client, row_id)
    assert row.source_deleted_at is not None


async def test_marker_source_needs_a_claim_even_when_the_global_gate_is_off(
    client, tmp_path, monkeypatch
):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "movie.mkv"
    target.write_bytes(b"payload")
    row_id, _ = await _add_file(
        client, library_id, source_root, "movie.mkv", completion_mode="marker"
    )
    monkeypatch.setattr(
        client.app.state.settings, "library_source_delete_requires_completion", False
    )
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "unproven"
    assert target.exists()


async def test_settle_source_still_needs_a_claim_when_the_global_gate_is_off(
    client, tmp_path, monkeypatch
):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "movie.mkv"
    target.write_bytes(b"payload")
    row_id, _ = await _add_file(
        client, library_id, source_root, "movie.mkv", completion_mode="settle"
    )
    monkeypatch.setattr(
        client.app.state.settings, "library_source_delete_requires_completion", False
    )
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "unproven"
    assert target.exists()


async def test_cleanup_reports_skipped_when_deletion_is_disabled(client, tmp_path):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "movie.mkv"
    target.write_bytes(b"payload")
    row_id, _ = await _add_file(
        client, library_id, source_root, "movie.mkv", delete_after_upload=False
    )
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "skipped"
    assert target.exists()


async def test_cleanup_reports_failure_when_the_path_escapes_the_root(client, tmp_path):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    outside = tmp_path / "outside.mkv"
    outside.write_bytes(b"payload")
    (source_root / "movie.mkv").write_bytes(b"payload")
    row_id, _ = await _add_file(client, library_id, source_root, "movie.mkv")
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        row.source_path = str(outside)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "failed"
    assert outside.exists()
    row = await _load(client, row_id)
    assert "escapes watch root" in (row.cleanup_error or "")


async def _job(client, library_id: int, root: Path) -> tuple[int, LibraryJob, Library]:
    async def add():
        async with client.app.state.db.write() as session:
            job = LibraryJob(
                library_id=library_id,
                kind="upload",
                root=str(root),
                options_json={"source": "watch"},
                status=LIB_JOB_QUEUED,
            )
            session.add(job)
            await session.flush()
            return job.id

    job_id = await add()
    async with client.app.state.db.read() as session:
        return job_id, await session.get(LibraryJob, job_id), await session.get(Library, library_id)


async def test_sources_are_kept_when_the_manifest_is_not_published(client, tmp_path, monkeypatch):
    library_id = _seed_library(client)
    job_id, job, library = await _job(client, library_id, tmp_path)
    worker = _worker(client)
    deleted: list[bool] = []

    async def fake_process(file_id, job_id, library_id, root, **kwargs):
        assert kwargs["delete_source"] is False, "per-file deletion must be deferred"
        return {"status": "done", "bytes": 1}

    async def fake_manifest(job_id, library_id, root):
        return False

    async def fake_delete(job, library, root, *, ephemeral):
        deleted.append(ephemeral)

    monkeypatch.setattr(worker, "_process_file", fake_process)
    monkeypatch.setattr(worker, "_write_manifest", fake_manifest)
    monkeypatch.setattr(worker, "_delete_job_sources", fake_delete)
    await worker._run_file_ids(job, library, tmp_path, [1], ephemeral=True)
    assert deleted == []
    async with client.app.state.db.read() as session:
        refreshed = await session.get(LibraryJob, job_id)
    assert "manifest was not published" in (refreshed.error or "")


async def test_sources_are_deleted_only_after_a_published_manifest(client, tmp_path, monkeypatch):
    library_id = _seed_library(client)
    job_id, job, library = await _job(client, library_id, tmp_path)
    worker = _worker(client)
    events: list[str] = []

    async def fake_process(file_id, job_id, library_id, root, **kwargs):
        return {"status": "done", "bytes": 1}

    async def fake_manifest(job_id, library_id, root):
        events.append("manifest")
        return True

    async def fake_delete(job, library, root, *, ephemeral):
        events.append(f"delete:{ephemeral}")

    monkeypatch.setattr(worker, "_process_file", fake_process)
    monkeypatch.setattr(worker, "_write_manifest", fake_manifest)
    monkeypatch.setattr(worker, "_delete_job_sources", fake_delete)
    await worker._run_file_ids(job, library, tmp_path, [1], ephemeral=True)
    assert events == ["manifest", "delete:True"]


async def test_manifest_coverage_reports_caption_only_files(client, tmp_path, monkeypatch):
    """AUD-004: a partial manifest must not silently drop channel parts."""
    from app.library import importer

    worker = _worker(client)
    manifest_file = importer.ImportFile("Movies/a.mp4", 5, "", "video/mp4", ())
    caption_only = importer.ImportFile("Movies/b.mp4", 5, "", "video/mp4", ())

    async def fake_scan(runtime, peer, job, limit=None):
        return importer.ParsedImport(files=[manifest_file, caption_only], errors=[])

    monkeypatch.setattr(worker, "_scan_captions", fake_scan)
    errors = await worker._manifest_coverage(
        None, None, None, [manifest_file]
    )
    assert len(errors) == 1
    assert "Movies/b.mp4" in errors[0]
    assert "no manifest entry" in errors[0]


async def test_manifest_coverage_can_be_disabled(client, monkeypatch):
    from app.library import importer

    worker = _worker(client)
    settings = client.app.state.settings
    previous = settings.library_import_coverage
    settings.library_import_coverage = False
    try:
        async def fail(*args, **kwargs):
            raise AssertionError("coverage scan must not run when disabled")

        monkeypatch.setattr(worker, "_scan_captions", fail)
        assert await worker._manifest_coverage(None, None, None, [importer.ImportFile("a.mp4", 5, "", "video/mp4", ())]) == []
    finally:
        settings.library_import_coverage = previous


class _FloodSender:
    def __init__(self, capture: int = 42) -> None:
        self.calls = 0
        self.capture = capture

    async def upload_library_range(self, *args, **kwargs):
        self.calls += 1
        from telethon import errors

        raise errors.FloodWaitError(request=None, capture=self.capture)


class _FloodRuntime:
    def __init__(self, capture: int = 42) -> None:
        self.client = object()
        self.sender = _FloodSender(capture)
        self.notes: list[int] = []
        self.flood_left = 0.0

    async def note_flood(self, seconds: int) -> None:
        self.notes.append(int(seconds))

    def throttled_for(self) -> float:
        return self.flood_left


async def test_flood_wait_puts_the_job_behind_the_server_deadline(client, tmp_path, monkeypatch):
    """AUD-016: no 300 s truncation, no sleeping while holding the upload slot."""
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "flood.mkv"
    target.write_bytes(b"x" * (1024 * 1024))
    row_id, _ = await _add_file(
        client, library_id, source_root, "flood.mkv", with_evidence=False
    )

    async def seed_job():
        async with client.app.state.db.write() as session:
            library = await session.get(Library, library_id)
            job = LibraryJob(
                library_id=library_id,
                kind="upload",
                root=str(tmp_path),
                status="running",
                total=1,
            )
            session.add(job)
            await session.flush()
            row = await session.get(LibraryFile, row_id)
            row.job_id = job.id
            row.status = "pending"
            return job.id, library.account_id

    job_id, account_id = client.portal.call(seed_job)
    worker = _worker(client)
    runtime = _FloodRuntime()
    worker.runtimes = {account_id: runtime}

    async def no_pace():
        return None

    monkeypatch.setattr(worker, "_pace", no_pace)
    with __import__("pytest").raises(jobs.RetryLater) as caught:
        await worker._process_file(row_id, job_id, library_id, source_root)
    assert caught.value.delay == 43
    assert runtime.notes == [42]

    await worker._retry(job_id, str(caught.value), delay=caught.value.delay)
    async with client.app.state.db.read() as session:
        job = await session.get(LibraryJob, job_id)
    assert job.status == LIB_JOB_QUEUED
    assert job.next_run_at is not None
    assert (job.next_run_at - __import__("app.utils", fromlist=["now"]).now()).total_seconds() > 40


async def test_flood_wait_long_deadline_is_persisted_not_truncated(
    client, tmp_path, monkeypatch
):
    """A 15 minute FloodWait must survive a restart, not become 300 s."""
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "long.mkv"
    target.write_bytes(b"x" * (1024 * 1024))
    row_id, _ = await _add_file(
        client, library_id, source_root, "long.mkv", with_evidence=False
    )

    async def seed_job():
        async with client.app.state.db.write() as session:
            library = await session.get(Library, library_id)
            job = LibraryJob(
                library_id=library_id,
                kind="upload",
                root=str(tmp_path),
                status="running",
                total=1,
            )
            session.add(job)
            await session.flush()
            row = await session.get(LibraryFile, row_id)
            row.job_id = job.id
            row.status = "pending"
            return job.id, library.account_id

    job_id, account_id = client.portal.call(seed_job)
    worker = _worker(client)
    runtime = _FloodRuntime(capture=900)
    worker.runtimes = {account_id: runtime}

    async def no_pace():
        return None

    monkeypatch.setattr(worker, "_pace", no_pace)
    with __import__("pytest").raises(jobs.RetryLater) as caught:
        await worker._process_file(row_id, job_id, library_id, source_root)
    assert caught.value.delay == 901
    assert runtime.notes == [900]
    await worker._retry(job_id, str(caught.value), delay=caught.value.delay)
    async with client.app.state.db.read() as session:
        job = await session.get(LibraryJob, job_id)
    assert (job.next_run_at - __import__("app.utils", fromlist=["now"]).now()).total_seconds() > 850


def test_a_bundle_claim_matches_each_member(client, tmp_path):
    worker = _worker(client)
    bundle = tmp_path / "bundle"
    bundle.mkdir()
    video = bundle / "movie.mkv"
    poster = bundle / "poster.jpg"
    video.write_bytes(b"video")
    poster.write_bytes(b"poster")
    files = []
    for path in (video, poster):
        stat = path.stat()
        files.append(
            {"path": path.name, "size": int(stat.st_size), "mtime_ns": int(stat.st_mtime_ns)}
        )
    (bundle / ".tgcopy-done").write_text(json.dumps({"producer": "amane", "files": files}))

    for path in (video, poster):
        stat = path.stat()
        assert worker._completion_claim(bundle, path, stat.st_size, stat.st_mtime_ns)
    # A file that is not in the claim (or changed after it) is not proven.
    assert not worker._completion_claim(bundle, bundle / "other.nfo", 1, 1)
    stat = poster.stat()
    assert not worker._completion_claim(bundle, poster, stat.st_size, stat.st_mtime_ns + 1)


async def test_cleanup_gate_requires_matching_verification_receipt(client, tmp_path):
    from app.db.models import LibraryFileCheck

    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "receipt.mkv"
    target.write_bytes(b"payload")
    row_id, _ = await _add_file(client, library_id, source_root, "receipt.mkv")
    _claim(target)

    async def fail_check():
        async with client.app.state.db.write() as session:
            check = (
                await session.execute(
                    select(LibraryFileCheck).where(LibraryFileCheck.file_id == row_id)
                )
            ).scalars().one()
            check.result = "failed"
            check.error_category = "integrity"

    client.portal.call(fail_check)
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "skipped"
    assert target.exists()
    row = await _load(client, row_id)
    assert row.cleanup_state == "retained"
    assert "no matching trusted verification receipt" in (row.cleanup_reason or "")


async def test_cleanup_gate_rejects_a_manifest_without_a_generation(client, tmp_path):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "manifest.mkv"
    target.write_bytes(b"payload")
    row_id, _ = await _add_file(client, library_id, source_root, "manifest.mkv")
    _claim(target)

    async def clear_manifest():
        async with client.app.state.db.write() as session:
            row = await session.get(LibraryFile, row_id)
            job = await session.get(LibraryJob, row.job_id)
            job.manifest_generation = 0

    client.portal.call(clear_manifest)
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "skipped"
    assert target.exists()
    row = await _load(client, row_id)
    assert "manifest receipt is incomplete" in (row.cleanup_reason or "")


async def test_cleanup_gate_rejects_same_size_new_inode(client, tmp_path):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "inode.mkv"
    target.write_bytes(b"payload")
    row_id, _ = await _add_file(client, library_id, source_root, "inode.mkv")
    _claim(target)
    stat = target.stat()
    replacement = source_root / "replacement.mkv"
    replacement.write_bytes(b"payload")
    import os

    os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    os.replace(replacement, target)
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "changed"
    assert target.exists(), "a same-size replacement is a new source generation"


async def test_cleanup_writes_a_deleted_receipt_before_reporting_success(client, tmp_path):
    from app.db.models import LibrarySourceCleanup

    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "receipt.mkv"
    target.write_bytes(b"payload")
    row_id, _ = await _add_file(client, library_id, source_root, "receipt.mkv")
    _claim(target)
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "deleted"

    async def receipts():
        async with client.app.state.db.read() as session:
            rows = list(
                (await session.execute(select(LibrarySourceCleanup))).scalars().all()
            )
            file_row = await session.get(LibraryFile, row_id)
            return rows, file_row

    rows, file_row = client.portal.call(receipts)
    assert [entry.state for entry in rows] == ["deleting", "deleted"]
    assert rows[-1].version_uuid == file_row.version_uuid
    assert rows[-1].check_id is not None
    assert rows[-1].manifest_generation == 1
    assert file_row.cleanup_state == "cleaned"
    assert file_row.cleanup_receipt["check_id"] == rows[-1].check_id


async def test_remove_source_without_evidence_keeps_the_file(client, tmp_path):
    library_id = _seed_library(client)
    target = tmp_path / "ephemeral.bin"
    target.write_bytes(b"payload")

    async def add():
        async with client.app.state.db.write() as session:
            library = await session.get(Library, library_id)
            library.root = str(tmp_path)
            job = LibraryJob(
                library_id=library_id,
                kind="upload",
                root=str(tmp_path),
                status=LIB_JOB_DONE,
                total=1,
                done=1,
            )
            session.add(job)
            await session.flush()
            row = LibraryFile(
                library_id=library_id,
                job_id=job.id,
                rel_path="ephemeral.bin",
                name="ephemeral.bin",
                size=7,
                mtime_ns=int(target.stat().st_mtime_ns),
                status=LIB_FILE_DONE,
            )
            session.add(row)
            await session.flush()
            return row.id

    row_id = client.portal.call(add)
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        library = await session.get(Library, library_id)
    assert await worker._remove_source(tmp_path, "ephemeral.bin", file_row=row, library=library) == "skipped"
    assert target.exists()
    row = await _load(client, row_id)
    assert row.cleanup_state == "retained"
    assert "legacy version is unknown" in (row.cleanup_reason or "")


async def test_remove_source_deletes_only_after_the_shared_gate(client, tmp_path):
    library_id = _seed_library(client)
    target = tmp_path / "ephemeral.bin"
    target.write_bytes(b"payload")

    async def add():
        async with client.app.state.db.write() as session:
            library = await session.get(Library, library_id)
            library.root = str(tmp_path)
            stat = target.stat()
            digest = hashlib.sha256(target.read_bytes()).hexdigest()
            job = LibraryJob(
                library_id=library_id,
                kind="upload",
                root=str(tmp_path),
                status=LIB_JOB_DONE,
                total=1,
                done=1,
            )
            session.add(job)
            await session.flush()
            row = LibraryFile(
                library_id=library_id,
                job_id=job.id,
                rel_path="ephemeral.bin",
                name="ephemeral.bin",
                ext="bin",
                media_kind="other",
                size=int(stat.st_size),
                mtime_ns=int(stat.st_mtime_ns),
                sha256=digest,
                hash_provenance="original_local_bound",
                version_uuid=uuid.uuid4().hex,
                status=LIB_FILE_DONE,
                part_count=1,
                message_ids=[123],
                source_ino=int(stat.st_ino),
                source_dev=int(stat.st_dev),
                mime="application/octet-stream",
            )
            session.add(row)
            await session.flush()
            part = LibraryPart(
                file_id=row.id,
                idx=0,
                offset=0,
                length=int(stat.st_size),
                message_id=123,
                channel_id=int(library.channel_id),
                document_id=901,
                document_size=int(stat.st_size),
                remote_account_id=int(library.account_id),
                send_random_id=123,
                status="verified",
            )
            session.add(part)
            await session.flush()
            row.parts_json = [
                {
                    "idx": 0,
                    "offset": 0,
                    "length": int(stat.st_size),
                    "message_id": 123,
                    "channel_id": int(library.channel_id),
                    "document_id": 901,
                    "document_size": int(stat.st_size),
                    "remote_account_id": int(library.account_id),
                    "status": "verified",
                }
            ]
            await _publish_cleanup_evidence(session, job, library, row, part)
            return row.id

    row_id = client.portal.call(add)
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        library = await session.get(Library, library_id)
    assert await worker._remove_source(tmp_path, "ephemeral.bin", file_row=row, library=library) == "deleted"
    assert not target.exists()
    row = await _load(client, row_id)
    assert row.source_deleted_at is not None
    assert row.cleanup_state == "cleaned"
    assert row.cleanup_receipt["check_id"] is not None


async def test_external_missing_is_terminal_and_does_not_duplicate_receipts(
    client, tmp_path
):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "gone.mkv"
    target.write_bytes(b"payload")
    row_id, source_id = await _add_file(client, library_id, source_root, "gone.mkv")
    target.unlink()
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        source = await session.get(LibraryWatchSource, source_id)
    await worker._cleanup_source(source)
    await worker._cleanup_source(source)
    row = await _load(client, row_id)
    assert row.source_deleted_at is None
    assert row.cleanup_state == "external_missing"
    async with client.app.state.db.read() as session:
        receipts = list(
            (
                await session.execute(
                    select(LibrarySourceCleanup).where(
                        LibrarySourceCleanup.file_id == row_id,
                        LibrarySourceCleanup.state == "external_missing",
                    )
                )
            ).scalars().all()
        )
    assert len(receipts) == 1, "a missing source must not append a receipt on every tick"


async def test_a_newer_failed_check_for_the_same_version_blocks_cleanup(
    client, tmp_path
):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "counter.mkv"
    target.write_bytes(b"payload")
    row_id, _ = await _add_file(client, library_id, source_root, "counter.mkv")
    _claim(target)

    async def add_failed():
        async with client.app.state.db.write() as session:
            row = await session.get(LibraryFile, row_id)
            check = (
                await session.execute(
                    select(LibraryFileCheck)
                    .where(LibraryFileCheck.file_id == row_id, LibraryFileCheck.result == "ok")
                    .order_by(LibraryFileCheck.id.desc())
                )
            ).scalars().first()
            session.add(
                LibraryFileCheck(
                    file_id=row.id,
                    library_id=row.library_id,
                    job_id=row.job_id,
                    account_id=check.account_id,
                    channel_id=check.channel_id,
                    file_version=check.file_version,
                    layout_hash=check.layout_hash,
                    layout_version=check.layout_version,
                    version_uuid=check.version_uuid,
                    mode="sample",
                    result="failed",
                    error_category="integrity",
                    identity_state="mismatch",
                    hash_source="local_source_vs_remote",
                    hash_provenance="original_local_bound",
                    bytes_checked=0,
                    finished_at=jobs.now() + timedelta(seconds=5),
                )
            )

    client.portal.call(add_failed)
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "skipped"
    assert target.exists()
    row = await _load(client, row_id)
    assert "counter-evidence" in (row.cleanup_reason or "")


async def test_a_failed_check_for_another_version_does_not_block_cleanup(
    client, tmp_path
):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "other.mkv"
    target.write_bytes(b"payload")
    row_id, _ = await _add_file(client, library_id, source_root, "other.mkv")
    _claim(target)

    async def add_failed():
        async with client.app.state.db.write() as session:
            row = await session.get(LibraryFile, row_id)
            check = (
                await session.execute(
                    select(LibraryFileCheck)
                    .where(LibraryFileCheck.file_id == row_id, LibraryFileCheck.result == "ok")
                    .order_by(LibraryFileCheck.id.desc())
                )
            ).scalars().first()
            session.add(
                LibraryFileCheck(
                    file_id=row.id,
                    library_id=row.library_id,
                    job_id=row.job_id,
                    account_id=check.account_id,
                    channel_id=check.channel_id,
                    file_version=check.file_version,
                    layout_hash=check.layout_hash,
                    layout_version=check.layout_version,
                    version_uuid="a-different-version",
                    mode="sample",
                    result="failed",
                    error_category="integrity",
                    identity_state="mismatch",
                    hash_source="local_source_vs_remote",
                    hash_provenance="original_local_bound",
                    bytes_checked=0,
                    finished_at=jobs.now() + timedelta(seconds=5),
                )
            )

    client.portal.call(add_failed)
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "deleted"
    assert not target.exists()


async def test_cleanup_gate_requires_the_manifest_ledger_and_captured_policy(
    client, tmp_path
):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "ledger.mkv"
    target.write_bytes(b"payload")
    row_id, source_id = await _add_file(client, library_id, source_root, "ledger.mkv")
    _claim(target)

    async def drop_ledger():
        async with client.app.state.db.write() as session:
            row = await session.get(LibraryFile, row_id)
            job = await session.get(LibraryJob, row.job_id)
            ledger = await session.scalar(
                select(LibraryManifestGeneration).where(
                    LibraryManifestGeneration.job_id == job.id,
                    LibraryManifestGeneration.generation == job.manifest_generation,
                )
            )
            await session.delete(ledger)

    client.portal.call(drop_ledger)
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "skipped"
    assert target.exists()
    row = await _load(client, row_id)
    assert "ledger" in (row.cleanup_reason or "")

    async def drop_policy():
        async with client.app.state.db.write() as session:
            row = await session.get(LibraryFile, row_id)
            job = await session.get(LibraryJob, row.job_id)
            job.options_json = {"source": "watch", "ephemeral": True}

    client.portal.call(drop_policy)
    row = await _load(client, row_id)
    assert await worker._delete_watch_source(row, source) == "skipped"
    assert target.exists()
    row = await _load(client, row_id)
    assert "authorization" in (row.cleanup_reason or "")


async def test_quarantine_restores_a_replacement_moved_during_cleanup(
    client, tmp_path, monkeypatch
):
    _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "race.mkv"
    target.write_bytes(b"old-payload")
    stat = target.stat()
    replacement = b"new-payload"
    replacement_path = source_root / "replacement.tmp"
    replacement_path.write_bytes(replacement)
    replacement_stat = replacement_path.stat()
    assert replacement_stat.st_ino != stat.st_ino
    worker = _worker(client)
    real_rename = jobs.os.rename

    def racing_rename(source, destination):
        if Path(source) == target:
            target.unlink()
            os.replace(replacement_path, target)
            os.utime(target, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        return real_rename(source, destination)

    monkeypatch.setattr(jobs.os, "rename", racing_rename)
    outcome, detail = client.portal.call(
        functools.partial(
            worker._delete_quarantined,
            target,
            expected_size=int(stat.st_size),
            expected_mtime=int(stat.st_mtime_ns),
            expected_ino=int(stat.st_ino),
            expected_dev=int(stat.st_dev),
            ext="mkv",
            integrity_mode="off",
        )
    )
    assert outcome == "changed"
    assert "restored" in detail
    assert target.exists()
    assert target.read_bytes() == replacement
    assert not list(source_root.glob(".tgcopy-cleanup-*"))


async def test_quarantine_accepts_ctime_change_caused_by_rename(client, tmp_path):
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "rename-ctime.mkv"
    target.write_bytes(b"payload")
    before = target.stat()
    worker = _worker(client)
    outcome, detail = client.portal.call(
        functools.partial(
            worker._delete_quarantined,
            target,
            expected_size=int(before.st_size),
            expected_mtime=int(before.st_mtime_ns),
            expected_ino=int(before.st_ino),
            expected_dev=int(before.st_dev),
            expected_ctime_ns=int(before.st_ctime_ns),
            ext="mkv",
            integrity_mode="off",
        )
    )
    assert outcome == "deleted", detail
    assert not target.exists()
    assert not list(source_root.glob(".tgcopy-cleanup-*"))


async def test_cleanup_gate_rejects_a_failed_or_unknown_verification(client, tmp_path):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "uncertain.mkv"
    target.write_bytes(b"payload")
    row_id, _ = await _add_file(client, library_id, source_root, "uncertain.mkv")
    _claim(target)

    async def break_check():
        async with client.app.state.db.write() as session:
            check = (
                await session.execute(
                    select(LibraryFileCheck).where(LibraryFileCheck.file_id == row_id)
                )
            ).scalars().one()
            check.result = "interrupted"
            check.error_category = "rate_limit"

    client.portal.call(break_check)
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "skipped"
    assert target.exists()


async def test_cleanup_gate_rejects_a_verify_mode_downgrade(client, tmp_path):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "downgrade.mkv"
    target.write_bytes(b"payload")
    row_id, _ = await _add_file(client, library_id, source_root, "downgrade.mkv")
    _claim(target)

    async def require_full():
        async with client.app.state.db.write() as session:
            library = await session.get(Library, library_id)
            library.verify_mode = "full"

    client.portal.call(require_full)
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "skipped"
    assert target.exists()
    row = await _load(client, row_id)
    assert "no matching trusted verification receipt" in (row.cleanup_reason or "")


async def test_cleanup_gate_rejects_an_unknown_manifest_result(client, tmp_path):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "manifest-unknown.mkv"
    target.write_bytes(b"payload")
    row_id, _ = await _add_file(client, library_id, source_root, "manifest-unknown.mkv")
    _claim(target)

    async def make_unknown():
        async with client.app.state.db.write() as session:
            row = await session.get(LibraryFile, row_id)
            job = await session.get(LibraryJob, row.job_id)
            job.manifest_state = "unknown"

    client.portal.call(make_unknown)
    worker = _worker(client)
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, row_id)
        source = await session.get(LibraryWatchSource, row.watch_source_id)
    assert await worker._delete_watch_source(row, source) == "skipped"
    assert target.exists()
    row = await _load(client, row_id)
    assert "manifest is not published" in (row.cleanup_reason or "")


async def test_quarantine_uses_a_short_name_for_long_source_names(client, tmp_path):
    _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / ("长" * 70 + ".mkv")
    target.write_bytes(b"payload")
    before = target.stat()
    worker = _worker(client)
    outcome, detail = client.portal.call(
        functools.partial(
            worker._delete_quarantined,
            target,
            expected_size=int(before.st_size),
            expected_mtime=int(before.st_mtime_ns),
            expected_ino=int(before.st_ino),
            expected_dev=int(before.st_dev),
            expected_ctime_ns=int(before.st_ctime_ns),
            ext="mkv",
            integrity_mode="off",
        )
    )
    assert outcome == "deleted", detail
    assert not target.exists()

    async def load():
        async with client.app.state.db.read() as session:
            return (
                await session.execute(
                    select(LibraryQuarantineIntent).order_by(LibraryQuarantineIntent.id.desc())
                )
            ).scalars().first()

    intent = client.portal.call(load)
    assert intent is not None
    assert intent.state == "deleted"
    assert len(Path(intent.quarantine_path).name.encode()) <= 35
    assert not Path(intent.quarantine_path).exists()


async def test_quarantine_lstat_failure_preserves_a_locatable_intent(
    client, tmp_path, monkeypatch
):
    _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "lstat-race.mkv"
    target.write_bytes(b"payload")
    before = target.stat()
    worker = _worker(client)
    real_lstat = jobs.os.lstat

    def failing_lstat(path):
        if Path(path).name.startswith(".tgcopy-cleanup-"):
            raise OSError("injected post-rename lstat failure")
        return real_lstat(path)

    monkeypatch.setattr(jobs.os, "lstat", failing_lstat)
    monkeypatch.setattr(worker, "_restore_quarantine", lambda *_args: False)
    outcome, detail = client.portal.call(
        functools.partial(
            worker._delete_quarantined,
            target,
            expected_size=int(before.st_size),
            expected_mtime=int(before.st_mtime_ns),
            expected_ino=int(before.st_ino),
            expected_dev=int(before.st_dev),
            expected_ctime_ns=int(before.st_ctime_ns),
            ext="mkv",
            integrity_mode="off",
        )
    )
    assert outcome == "quarantine_conflict", detail
    assert not target.exists()
    preserved = list(source_root.glob(".tgcopy-cleanup-*"))
    assert len(preserved) == 1
    assert preserved[0].read_bytes() == b"payload"

    async def load():
        async with client.app.state.db.read() as session:
            return (
                await session.execute(
                    select(LibraryQuarantineIntent).order_by(LibraryQuarantineIntent.id.desc())
                )
            ).scalars().first()

    intent = client.portal.call(load)
    assert intent is not None
    assert intent.state == "quarantine_conflict"
    assert Path(intent.quarantine_path) == preserved[0]


async def test_quarantine_recovery_never_overwrites_a_new_occupant(client, tmp_path):
    _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "occupied.mkv"
    target.write_bytes(b"old-payload")
    before = target.stat()
    quarantine = source_root / ".tgcopy-cleanup-intent-1.occupied.mkv"
    os.rename(target, quarantine)
    target.write_bytes(b"new-occupant")
    worker = _worker(client)

    async def seed():
        async with client.app.state.db.write() as session:
            session.add(
                LibraryQuarantineIntent(
                    attempt_id="intent-1",
                    state="pending",
                    outcome="moved",
                    source_path=str(target),
                    quarantine_path=str(quarantine),
                    source_size=int(before.st_size),
                    source_mtime_ns=int(before.st_mtime_ns),
                    source_ino=int(before.st_ino),
                    source_dev=int(before.st_dev),
                    source_ctime_ns=int(before.st_ctime_ns),
                )
            )

    client.portal.call(seed)
    client.portal.call(worker._recover_quarantine_intents)

    async def load():
        async with client.app.state.db.read() as session:
            return await session.get(LibraryQuarantineIntent, 1)

    intent = client.portal.call(load)
    assert intent.state == "quarantine_conflict"
    assert intent.outcome == "path_occupied"
    assert target.read_bytes() == b"new-occupant"
    assert quarantine.exists()
    assert quarantine.read_bytes() == b"old-payload"


async def test_unfinished_quarantine_intent_is_restored_and_not_reported_deleted(
    client, tmp_path
):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "unfinished.mkv"
    target.write_bytes(b"payload")
    before = target.stat()
    quarantine = source_root / ".tgcopy-cleanup-intent-2.unfinished.mkv"
    os.rename(target, quarantine)
    worker = _worker(client)

    async def seed():
        async with client.app.state.db.write() as session:
            row = LibraryFile(
                library_id=library_id,
                rel_path="unfinished.mkv",
                name="unfinished.mkv",
                size=int(before.st_size),
                mtime_ns=int(before.st_mtime_ns),
                sha256="b" * 64,
                hash_provenance="original_local_bound",
                version_uuid="v-unfinished",
                status=LIB_FILE_DONE,
                cleanup_state="deleting",
                cleanup_reason="cleanup started",
            )
            session.add(row)
            await session.flush()
            session.add(
                LibraryQuarantineIntent(
                    attempt_id="intent-2",
                    library_id=library_id,
                    file_id=row.id,
                    version_uuid="v-unfinished",
                    state="pending",
                    outcome="moved",
                    source_path=str(target),
                    quarantine_path=str(quarantine),
                    source_size=int(before.st_size),
                    source_mtime_ns=int(before.st_mtime_ns),
                    source_ino=int(before.st_ino),
                    source_dev=int(before.st_dev),
                    source_ctime_ns=int(before.st_ctime_ns),
                )
            )
            return row.id

    row_id = client.portal.call(seed)
    client.portal.call(worker._recover_quarantine_intents)

    async def load():
        async with client.app.state.db.read() as session:
            row = await session.get(LibraryFile, row_id)
            intents = (
                await session.execute(
                    select(LibraryQuarantineIntent).order_by(LibraryQuarantineIntent.id)
                )
            ).scalars().all()
            receipts = (
                await session.execute(
                    select(LibrarySourceCleanup).where(LibrarySourceCleanup.file_id == row_id)
                )
            ).scalars().all()
            return row, intents[-1], receipts

    row, intent, receipts = client.portal.call(load)
    assert intent.state == "restored"
    assert target.exists()
    assert target.read_bytes() == b"payload"
    assert not quarantine.exists()
    assert row.cleanup_state == "unknown"
    assert not any(item.state in {"deleted", "cleaned"} for item in receipts)
    assert any(item.state == "unknown" for item in receipts)


async def test_unresolved_intent_blocks_missing_cleanup_and_watch_rearm(
    client, tmp_path
):
    from app.library import scanner

    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "frozen.mkv"
    target.write_bytes(b"payload")
    row_id, source_id = await _add_file(client, library_id, source_root, "frozen.mkv")
    worker = _worker(client)

    async def add_unresolved():
        async with client.app.state.db.write() as session:
            row = await session.get(LibraryFile, row_id)
            session.add(
                LibraryQuarantineIntent(
                    attempt_id="unresolved-057",
                    library_id=library_id,
                    file_id=row.id,
                    version_uuid=str(row.version_uuid),
                    state="unknown",
                    outcome="unknown",
                    source_path=str(target),
                    quarantine_path=str(source_root / ".tgcopy-cleanup-unknown"),
                    source_ino=int(row.source_ino),
                    source_dev=int(row.source_dev),
                )
            )
            source = await session.get(LibraryWatchSource, source_id)
            return source

    source = client.portal.call(add_unresolved)
    await worker._cleanup_source(source)
    row = await _load(client, row_id)
    assert target.exists()
    assert row.cleanup_state != "external_missing"
    assert row.source_deleted_at is None

    # Even when the source is gone, an unresolved attempt must not be
    # reclassified as an external deletion.
    target.unlink()
    await worker._cleanup_source(source)
    row = await _load(client, row_id)
    assert row.cleanup_state != "external_missing"
    assert row.source_deleted_at is None

    async def arm_identity():
        async with client.app.state.db.write() as session:
            row = await session.get(LibraryFile, row_id)
            row.source_ctime_ns = 0
            library = await session.get(Library, library_id)
            source = await session.get(LibraryWatchSource, source_id)
            return library, source, row

    library, source, row = client.portal.call(arm_identity)
    target.write_bytes(b"payload")
    item = scanner.ScanItem(
        rel_path="Movies/frozen.mkv", abs_path=target, size=int(row.size),
        mtime_ns=int(row.mtime_ns), ext="mkv", media_kind="video",
        ino=int(row.source_ino), dev=int(row.source_dev), ctime_ns=0,
    )
    paths = await worker._queue_watch_items(library, source, [(item, "Movies/frozen.mkv")])
    assert paths == []
    after = await _load(client, row_id)
    assert after.cleanup_state != "cleaned"
    assert after.job_id is not None


async def test_quarantine_failure_backoff_and_retry_after_cooldown(
    client, tmp_path, monkeypatch
):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "retry.mkv"
    target.write_bytes(b"payload")
    before = target.stat()
    row_id, _source_id = await _add_file(client, library_id, source_root, "retry.mkv")
    row = await _load(client, row_id)
    worker = _worker(client)
    kwargs = dict(
        expected_size=int(before.st_size), expected_mtime=int(before.st_mtime_ns),
        expected_ino=int(before.st_ino), expected_dev=int(before.st_dev),
        expected_ctime_ns=int(before.st_ctime_ns), ext="mkv", integrity_mode="off",
    )
    real_rename = jobs.os.rename

    def failing_rename(*args, **kwargs):
        raise OSError(36, "File name too long")

    monkeypatch.setattr(jobs.os, "rename", failing_rename)
    outcome, detail = await worker._delete_quarantined(target, file_row=row, **kwargs)
    assert outcome == "failed" and "File name too long" in detail
    assert target.exists()

    # The immediate retry is blocked by the persisted cooldown and does not
    # create another failed intent.
    blocked = await worker._delete_quarantined(target, file_row=await _load(client, row_id), **kwargs)
    assert blocked[0] == "busy"

    async def intents():
        async with client.app.state.db.read() as session:
            return list((await session.execute(
                select(LibraryQuarantineIntent).order_by(LibraryQuarantineIntent.id)
            )).scalars().all())

    first = await intents()
    assert len(first) == 1
    assert first[0].state == "failed"
    assert first[0].retry_count == 0
    assert first[0].next_retry_at is not None
    assert not first[0].quarantine_path.endswith("retry.mkv")

    async def cool_down():
        async with client.app.state.db.write() as session:
            intent = await session.get(LibraryQuarantineIntent, first[0].id)
            intent.next_retry_at = jobs.now() - timedelta(seconds=1)

    await cool_down()
    monkeypatch.setattr(jobs.os, "rename", real_rename)
    outcome, _detail = await worker._delete_quarantined(target, file_row=await _load(client, row_id), **kwargs)
    assert outcome == "deleted"
    assert not target.exists()
    second = await intents()
    assert len(second) == 2
    assert second[1].state == "deleted"
    assert second[1].retry_count == 1


async def test_partial_restore_keeps_both_paths_as_conflict(
    client, tmp_path, monkeypatch
):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "partial.mkv"
    target.write_bytes(b"payload")
    before = target.stat()
    quarantine = source_root / ".tgcopy-cleanup-partial"
    os.rename(target, quarantine)
    worker = _worker(client)

    async def seed():
        async with client.app.state.db.write() as session:
            row = LibraryFile(
                library_id=library_id, rel_path="partial.mkv", name="partial.mkv",
                size=int(before.st_size), mtime_ns=int(before.st_mtime_ns),
                sha256="e" * 64, hash_provenance="original_local_bound",
                version_uuid="v-partial", status=LIB_FILE_DONE,
                cleanup_state="deleting", cleanup_reason="cleanup started",
            )
            session.add(row)
            await session.flush()
            session.add(LibraryQuarantineIntent(
                attempt_id="partial-057", library_id=library_id, file_id=row.id,
                version_uuid="v-partial", state="pending", outcome="moved",
                source_path=str(target), quarantine_path=str(quarantine),
                source_size=int(before.st_size), source_mtime_ns=int(before.st_mtime_ns),
                source_ino=int(before.st_ino), source_dev=int(before.st_dev),
                source_ctime_ns=int(before.st_ctime_ns),
            ))
            return row.id

    row_id = client.portal.call(seed)
    real_unlink = jobs.os.unlink

    def failing_unlink(path, *args, **kwargs):
        if Path(path) == quarantine:
            raise OSError("injected unlink failure")
        return real_unlink(path, *args, **kwargs)

    monkeypatch.setattr(jobs.os, "unlink", failing_unlink)
    await worker._recover_quarantine_intents()

    async def load():
        async with client.app.state.db.read() as session:
            row = await session.get(LibraryFile, row_id)
            intent = (await session.execute(
                select(LibraryQuarantineIntent).where(
                    LibraryQuarantineIntent.attempt_id == "partial-057"
                )
            )).scalar_one()
            receipts = list((await session.execute(
                select(LibrarySourceCleanup).where(LibrarySourceCleanup.file_id == row_id)
            )).scalars().all())
            return row, intent, receipts

    row, intent, receipts = await load()
    assert intent.state == "quarantine_conflict"
    assert intent.outcome == "restore_failed"
    assert target.exists() and quarantine.exists()
    assert row.cleanup_state == "quarantine_conflict"
    assert not any(item.state in {"deleted", "cleaned"} for item in receipts)
    assert any(item.state == "quarantine_conflict" for item in receipts)


async def test_pending_recovery_is_not_starved_by_persistent_conflicts(
    client, tmp_path
):
    library_id = _seed_library(client)
    source_root = tmp_path / "watch"
    source_root.mkdir()
    target = source_root / "new.mkv"
    target.write_bytes(b"payload")
    before = target.stat()
    quarantine = source_root / ".tgcopy-cleanup-new"
    os.rename(target, quarantine)
    worker = _worker(client)

    async def seed():
        async with client.app.state.db.write() as session:
            for i in range(101):
                session.add(LibraryQuarantineIntent(
                    attempt_id=f"stuck-{i:03d}", library_id=library_id,
                    state="quarantine_conflict", outcome="path_occupied",
                    source_path=str(source_root / f"stuck-{i}.mkv"),
                    quarantine_path=str(source_root / f".tgcopy-cleanup-stuck-{i}"),
                ))
            session.add(LibraryQuarantineIntent(
                attempt_id="pending-new", library_id=library_id, state="pending",
                outcome="moved", source_path=str(target),
                quarantine_path=str(quarantine),
                source_size=int(before.st_size), source_mtime_ns=int(before.st_mtime_ns),
                source_ino=int(before.st_ino), source_dev=int(before.st_dev),
                source_ctime_ns=int(before.st_ctime_ns),
            ))

    client.portal.call(seed)
    await worker._recover_quarantine_intents()

    async def states():
        async with client.app.state.db.read() as session:
            rows = list((await session.execute(
                select(LibraryQuarantineIntent)
            )).scalars().all())
            return {row.attempt_id: row.state for row in rows}, worker._quarantine_recovery_cursor

    states_by_attempt, cursor = await states()
    assert states_by_attempt["pending-new"] == "restored"
    assert target.exists()
    assert not quarantine.exists()
    assert states_by_attempt["stuck-000"] == "quarantine_conflict"
    assert cursor is not None


async def test_deleted_intent_without_final_receipt_is_not_promoted_to_success(client):
    """A crash after unlink but before the final receipt stays unresolved."""
    library_id = _seed_library(client)
    worker = _worker(client)

    async def seed():
        async with client.app.state.db.write() as session:
            row = LibraryFile(
                library_id=library_id, rel_path="gone/lost.mkv", name="lost.mkv",
                size=7, mtime_ns=1, sha256="f" * 64,
                hash_provenance="original_local_bound", version_uuid="v-lost",
                status=LIB_FILE_DONE, cleanup_state="deleting",
                cleanup_reason="cleanup gate passed",
            )
            session.add(row)
            await session.flush()
            session.add(LibraryQuarantineIntent(
                attempt_id="lost-receipt", library_id=library_id, file_id=row.id,
                version_uuid="v-lost", state="deleted", outcome="deleted",
                source_path="/srv/watch/gone/lost.mkv",
                quarantine_path="/srv/watch/gone/.tgcopy-cleanup-lost",
            ))
            return row.id

    row_id = client.portal.call(seed)
    await worker._recover_quarantine_intents()

    async def load():
        async with client.app.state.db.read() as session:
            row = await session.get(LibraryFile, row_id)
            intent = (await session.execute(
                select(LibraryQuarantineIntent).where(
                    LibraryQuarantineIntent.attempt_id == "lost-receipt"
                )
            )).scalar_one()
            receipts = list((await session.execute(
                select(LibrarySourceCleanup).where(LibrarySourceCleanup.file_id == row_id)
            )).scalars().all())
            return row, intent, receipts

    row, intent, receipts = await load()
    assert intent.state == "unknown"
    assert intent.outcome == "deleted_receipt_missing"
    assert row.cleanup_state == "unknown"
    assert row.cleanup_receipt is None
    assert row.source_deleted_at is None
    assert receipts == []


async def test_receipted_deleted_intent_is_not_misclassified_on_recovery(client):
    """Legacy deleted intents with a durable receipt stay recorded, not conflicts."""
    library_id = _seed_library(client)
    worker = _worker(client)

    async def seed():
        async with client.app.state.db.write() as session:
            row = LibraryFile(
                library_id=library_id, rel_path="done/ok.mkv", name="ok.mkv",
                size=7, mtime_ns=1, sha256="a" * 64,
                hash_provenance="original_local_bound", version_uuid="v-ok",
                status=LIB_FILE_DONE, cleanup_state="cleaned",
                source_deleted_at=now(),
            )
            session.add(row)
            await session.flush()
            session.add(LibraryQuarantineIntent(
                attempt_id="receipted-delete", library_id=library_id, file_id=row.id,
                version_uuid="v-ok", state="deleted", outcome="deleted",
                source_path="/srv/watch/done/ok.mkv",
                source_size=7, source_ino=5, source_dev=6,
                quarantine_path="/srv/watch/done/.tgcopy-cleanup-ok",
                created_at=now() - timedelta(seconds=2),
            ))
            session.add(LibrarySourceCleanup(
                file_id=row.id, library_id=library_id, version_uuid="v-ok",
                state="deleted", reason="/srv/watch/done/.tgcopy-cleanup-ok",
                source_path="/srv/watch/done/ok.mkv", source_size=7,
                source_ino=5, source_dev=6,
                created_at=now() - timedelta(seconds=1),
            ))
            return row.id

    row_id = client.portal.call(seed)
    await worker._recover_quarantine_intents()

    async def load():
        async with client.app.state.db.read() as session:
            row = await session.get(LibraryFile, row_id)
            intent = (await session.execute(
                select(LibraryQuarantineIntent).where(
                    LibraryQuarantineIntent.attempt_id == "receipted-delete"
                )
            )).scalar_one()
            return row, intent

    row, intent = await load()
    assert intent.state == "deleted"
    assert intent.outcome == "deleted_recorded"
    assert row.cleanup_state == "cleaned"
    assert row.cleanup_reason == ""


async def test_false_missing_conflict_with_deleted_receipt_is_repaired(client):
    """The v0.1.41 reconciliation bug is repaired only from a matching receipt."""
    library_id = _seed_library(client)
    worker = _worker(client)

    async def seed():
        async with client.app.state.db.write() as session:
            source = LibraryWatchSource(
                library_id=library_id, path="/srv/watch/fixed", label="Fixed",
                target_prefix="Movies", include_mode="all", recursive=True,
                delete_after_upload=True, completion_mode="settle",
                settle_seconds=0, enabled=True, last_error="",
            )
            session.add(source)
            await session.flush()
            row = LibraryFile(
                library_id=library_id, watch_source_id=source.id,
                rel_path="Movies/fixed.mkv", name="fixed.mkv", size=7,
                mtime_ns=1, sha256="b" * 64,
                hash_provenance="original_local_bound", version_uuid="v-fixed",
                status=LIB_FILE_DONE, cleanup_state="quarantine_conflict",
                cleanup_reason="unfinished quarantine intent has no source or quarantine object; review required",
                cleanup_receipt={"file_id": 0, "version_uuid": "v-fixed"},
                source_deleted_at=now(),
            )
            session.add(row)
            await session.flush()
            row.cleanup_receipt = {**row.cleanup_receipt, "file_id": row.id}
            session.add(LibraryQuarantineIntent(
                attempt_id="false-missing", library_id=library_id, file_id=row.id,
                version_uuid="v-fixed", state="quarantine_conflict", outcome="missing",
                detail="unfinished quarantine intent has no source or quarantine object; review required",
                source_path="/srv/watch/fixed/Movies/fixed.mkv",
                source_size=7, source_ino=15, source_dev=16,
                quarantine_path="/srv/watch/fixed/Movies/.tgcopy-cleanup-fixed",
                created_at=now() - timedelta(seconds=2),
            ))
            session.add(LibrarySourceCleanup(
                file_id=row.id, library_id=library_id, version_uuid="v-fixed",
                state="deleted", reason="/srv/watch/fixed/Movies/.tgcopy-cleanup-fixed",
                source_path="/srv/watch/fixed/Movies/fixed.mkv", source_size=7,
                source_ino=15, source_dev=16,
                created_at=now() - timedelta(seconds=1),
            ))
            return row.id

    row_id = client.portal.call(seed)
    await worker._recover_quarantine_intents()

    async def load():
        async with client.app.state.db.read() as session:
            row = await session.get(LibraryFile, row_id)
            intent = (await session.execute(
                select(LibraryQuarantineIntent).where(
                    LibraryQuarantineIntent.attempt_id == "false-missing"
                )
            )).scalar_one()
            return row, intent

    row, intent = await load()
    assert intent.state == "deleted"
    assert intent.outcome == "deleted_recorded"
    assert row.cleanup_state == "cleaned"
    assert row.cleanup_reason == ""


async def test_cleanup_cas_does_not_write_to_an_empty_or_changed_version(client):
    """A receipt from another version cannot mutate the current file row."""
    library_id = _seed_library(client)
    worker = _worker(client)

    async def seed():
        async with client.app.state.db.write() as session:
            row = LibraryFile(
                library_id=library_id, rel_path="cas/empty.mkv", name="empty.mkv",
                size=1, mtime_ns=1, sha256="c" * 64,
                hash_provenance="original_local_bound", version_uuid="",
                status=LIB_FILE_DONE, cleanup_state="retained",
            )
            session.add(row)
            await session.flush()
            return row.id

    row_id = client.portal.call(seed)
    await worker._set_cleanup_file(row_id, "v-old", cleanup_state="cleaned")
    await worker._set_cleanup_file(row_id, "v-other", cleanup_state="cleaned")

    async def load():
        async with client.app.state.db.read() as session:
            return await session.get(LibraryFile, row_id)

    row = await load()
    assert row.cleanup_state == "retained"


async def test_ambiguous_legacy_receipt_does_not_repair_a_conflict(client):
    """Path-only legacy receipts are not enough to rewrite a conflict."""
    library_id = _seed_library(client)
    worker = _worker(client)

    async def seed():
        async with client.app.state.db.write() as session:
            row = LibraryFile(
                library_id=library_id,
                rel_path="Movies/legacy.mkv", name="legacy.mkv", size=7,
                mtime_ns=1, sha256="d" * 64,
                hash_provenance="original_local_bound", version_uuid="v-legacy",
                status=LIB_FILE_DONE, cleanup_state="quarantine_conflict",
                cleanup_reason="unfinished quarantine intent has no source or quarantine object; review required",
                cleanup_receipt={"file_id": 0, "version_uuid": "v-legacy"},
                source_deleted_at=now(),
            )
            session.add(row)
            await session.flush()
            row.cleanup_receipt = {**row.cleanup_receipt, "file_id": row.id}
            session.add(LibraryQuarantineIntent(
                attempt_id="legacy-ambiguous", library_id=library_id, file_id=row.id,
                version_uuid="v-legacy", state="quarantine_conflict", outcome="missing",
                detail="unfinished quarantine intent has no source or quarantine object; review required",
                source_path="/srv/watch/Movies/legacy.mkv",
                source_size=7,
                quarantine_path="/srv/watch/Movies/.tgcopy-cleanup-legacy",
                created_at=now() - timedelta(seconds=2),
            ))
            session.add(LibrarySourceCleanup(
                file_id=row.id, library_id=library_id, version_uuid="v-legacy",
                state="deleted", reason="/srv/watch/Movies/.tgcopy-cleanup-legacy",
                source_path="/srv/watch/Movies/legacy.mkv",
                created_at=now() - timedelta(seconds=1),
            ))
            return row.id

    row_id = client.portal.call(seed)
    await worker._recover_quarantine_intents()

    async def load():
        async with client.app.state.db.read() as session:
            row = await session.get(LibraryFile, row_id)
            intent = (await session.execute(
                select(LibraryQuarantineIntent).where(
                    LibraryQuarantineIntent.attempt_id == "legacy-ambiguous"
                )
            )).scalar_one()
            return row, intent

    row, intent = await load()
    assert intent.state == "quarantine_conflict"
    assert row.cleanup_state == "quarantine_conflict"
    assert row.source_deleted_at is not None
