"""AUD-009 / AUD-004: cleanup reports what happened and runs after the manifest."""

from __future__ import annotations

import json
import struct
from pathlib import Path

from app.db.models import (
    LIB_FILE_DONE,
    LIB_JOB_DONE,
    LIB_JOB_QUEUED,
    Account,
    Destination,
    Library,
    LibraryFile,
    LibraryJob,
    LibraryWatchSource,
)
from app.library import jobs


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
):
    async def add():
        async with client.app.state.db.write() as session:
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
            row = LibraryFile(
                library_id=library_id,
                watch_source_id=source.id,
                rel_path=f"Movies/{name}",
                name=name,
                ext=path.suffix.lstrip("."),
                media_kind="video",
                size=int(stat.st_size),
                mtime_ns=int(stat.st_mtime_ns),
                status=LIB_FILE_DONE,
                job_id=job_id,
                part_count=1,
                message_ids=[123],
                parts_json=[],
                source_path=str(path),
                mime="video/mp4",
            )
            session.add(row)
            await session.flush()
            return row.id, source.id

    return await add()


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
            job.status = LIB_JOB_DONE
            job.manifest_state = "sent"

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
    row_id, _ = await _add_file(client, library_id, source_root, "flood.mkv")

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
    row_id, _ = await _add_file(client, library_id, source_root, "long.mkv")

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
