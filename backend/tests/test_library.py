"""Media library: path safety, part sizing, chunk cache, API and WebDAV surface."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import struct
import time
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from app.api import routes_library
from app.db.models import (
    LIB_CHECK_FAILED,
    LIB_CHECK_OK,
    LIB_CHECK_QUEUED,
    LIB_FILE_DONE,
    LIB_FILE_UPLOADING,
    LIB_JOB_DONE,
    LIB_JOB_FAILED,
    LIB_JOB_QUEUED,
    LIB_PART_SENT,
    LIB_PART_UPLOADING,
    LIB_PART_VERIFIED,
    Account,
    Destination,
    Library,
    LibraryDir,
    LibraryFile,
    LibraryFileCheck,
    LibraryFileVersion,
    LibraryJob,
    LibraryPart,
    LibraryWatchSource,
)
from app.library import importer, jobs, scanner, source_roles, uploader, verification
from app.library.cache import ChunkCache, MissingPart
from app.library.runtime import AccountMismatch, library_runtime
from sqlalchemy import event, func, insert, select, text


def test_clean_rel_rejects_escapes():
    assert scanner.clean_rel("Movies/a.mkv") == "Movies/a.mkv"
    for bad in ("../etc/passwd", "/etc/passwd", "Movies/../../etc/passwd", ".hidden/file.mkv"):
        with pytest.raises(scanner.PathError):
            scanner.clean_rel(bad)


def test_source_matches_refuses_replaced_file(tmp_path):
    path = tmp_path / "video.mp4"
    path.write_bytes(b"a" * 16)
    stat_result = path.stat()
    assert jobs.source_matches(path, stat_result.st_size, stat_result.st_mtime_ns)

    path.write_bytes(b"b" * 32)
    assert not jobs.source_matches(path, stat_result.st_size, stat_result.st_mtime_ns)
    assert jobs.source_matches(tmp_path / "already-gone.mp4", 1, 1)


def test_resolve_rejects_symlink_escape(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside.mkv"
    outside.write_bytes(b"secret")
    (root / "link.mkv").symlink_to(outside)
    with pytest.raises(scanner.PathError):
        scanner.resolve(root, "link.mkv")


def test_scan_skips_hidden_symlinks_and_empty_files(tmp_path):
    root = tmp_path / "root"
    (root / "Movies").mkdir(parents=True)
    (root / "Movies" / "a.mkv").write_bytes(b"x" * 10)
    (root / "Movies" / "empty.mkv").write_bytes(b"")
    (root / ".hidden").write_bytes(b"x" * 10)
    (root / "note.txt").write_text("not media")
    outside = tmp_path / "outside.mkv"
    outside.write_bytes(b"x" * 10)
    (root / "Movies" / "link.mkv").symlink_to(outside)
    items = list(scanner.iter_media(root, ["Movies"], max_files=100))
    assert [item.rel_path for item in items] == ["Movies/a.mkv"]


def test_explicit_non_media_file_is_indexed(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    (root / "note.md").write_text("hello")
    (root / "other.exe").write_bytes(b"x" * 10)
    items = list(scanner.iter_media(root, ["note.md", "other.exe"], max_files=10))
    assert {item.rel_path for item in items} == {"note.md", "other.exe"}
    assert {item.media_kind for item in items} == {"other"}
    # A directory walk still ignores non-media files.
    assert list(scanner.iter_media(root, [], max_files=10)) == []


def test_scan_inbox_accepts_any_extension(tmp_path):
    root = tmp_path / "root"
    inbox = root / "Inbox"
    (inbox / "nested").mkdir(parents=True)
    (inbox / "movie.mkv").write_bytes(b"x" * 10)
    (inbox / "notes.md").write_text("hello")
    (inbox / "setup.exe").write_bytes(b"x" * 10)
    (inbox / ".hidden").write_bytes(b"x" * 10)
    (inbox / "empty.bin").write_bytes(b"")
    outside = tmp_path / "outside.bin"
    outside.write_bytes(b"x" * 10)
    (inbox / "link.bin").symlink_to(outside)
    (inbox / "nested" / "archive.zip").write_bytes(b"x" * 10)
    items = scanner.scan_inbox(root, inbox, max_files=100)
    assert {item.rel_path for item in items} == {
        "Inbox/movie.mkv",
        "Inbox/notes.md",
        "Inbox/setup.exe",
        "Inbox/nested/archive.zip",
    }
    assert {item.media_kind for item in items} >= {"video", "other"}


def test_scan_source_skips_temporary_downloads(tmp_path):
    root = tmp_path / "qb"
    root.mkdir()
    (root / "movie.mkv").write_bytes(b"x" * 10)
    (root / "movie.mkv.part").write_bytes(b"x" * 10)
    (root / "movie.mkv.!qB").write_bytes(b"x" * 10)
    (root / "movie.mkv.tmp").write_bytes(b"x" * 10)
    (root / "movie.mkv.crdownload").write_bytes(b"x" * 10)
    (root / "movie.mkv.tgcopy-done").write_text("{}")
    (root / "movie.mkv.tgcopy-done.123.prune").write_text("{}")
    (root / ".qBittorrent").mkdir()
    (root / ".qBittorrent" / "hidden.mkv").write_bytes(b"x" * 10)
    items = scanner.scan_source(root, include_mode="all", max_files=100)
    assert [item.rel_path for item in items] == ["movie.mkv"]
    media_items = scanner.scan_source(root, include_mode="media", max_files=100)
    assert [item.rel_path for item in media_items] == ["movie.mkv"]


def test_scan_source_video_mode_excludes_sidecars(tmp_path):
    root = tmp_path / "finish"
    root.mkdir()
    (root / "movie.mkv").write_bytes(b"x" * 10)
    (root / "movie.nfo").write_text("<movie/>")
    (root / "poster.jpg").write_bytes(b"x" * 10)
    (root / "movie.srt").write_text("1")
    items = scanner.scan_source(root, include_mode="video", max_files=100)
    assert [item.rel_path for item in items] == ["movie.mkv"]


def test_part_sizing_respects_telegram_limits():
    assert uploader.choose_part_bytes(0, premium=False, max_upload_bytes=2 * 1024**3) == 1900 * 1024**2
    assert uploader.choose_part_bytes(0, premium=True, max_upload_bytes=4 * 1024**3) == 3900 * 1024**2
    # A configured value is capped, never trusted blindly.
    assert uploader.choose_part_bytes(8 * 1024**3, premium=False, max_upload_bytes=2 * 1024**3) <= 1900 * 1024**2
    assert uploader.part_count(2_500_000_000, 1900 * 1024**2) == 2
    caption = uploader.part_caption("Movies/" + "x" * 1200, 0, 2, 1234, "a" * 64)
    assert len(caption) <= 1024
    assert "#tgcopy k=" in caption and "p=1/2" in caption
    versioned = uploader.part_caption("Movies/a.mp4", 0, 2, 5, "a" * 64, "abc123")
    assert " v=abc123" in versioned
    assert uploader.caption_identity_matches(versioned, "Movies/a.mp4", 0, 2, 5, "a" * 64)
    assert not uploader.caption_identity_matches(versioned, "Movies/b.mp4", 0, 2, 5, "a" * 64)


def test_part_sizing_rejects_an_impossible_upload_limit():
    with pytest.raises(ValueError):
        uploader.choose_part_bytes(0, premium=False, max_upload_bytes=1024 * 1024)
    with pytest.raises(ValueError):
        uploader.choose_part_bytes(1024 * 1024, premium=False, max_upload_bytes=2 * 1024**3)


def test_hash_range_rejects_short_read_and_invalid_bounds(tmp_path):
    path = tmp_path / "tiny.bin"
    path.write_bytes(b"abc")
    with pytest.raises(ValueError, match="exceeds file size|short read"):
        uploader._hash_sync(str(path), 0, 100)
    with pytest.raises(ValueError):
        uploader._hash_sync(str(path), -1, 1)
    with pytest.raises(ValueError):
        uploader._hash_sync(str(path), 2, 2)
    assert uploader._hash_sync(str(path), 1, 2) == hashlib.sha256(b"bc").hexdigest()


async def test_chunk_cache_single_flight(tmp_path):
    cache = ChunkCache(tmp_path, max_bytes=10 * 1024**2, chunk_bytes=1024, min_free_bytes=0)
    calls = 0

    async def loader() -> bytes:
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return b"x" * 1024

    first, second = await asyncio.gather(
        cache.get(library_id=1, sha256="a" * 64, part_idx=0, chunk_idx=0, loader=loader),
        cache.get(library_id=1, sha256="a" * 64, part_idx=0, chunk_idx=0, loader=loader),
    )
    assert first == second == b"x" * 1024
    assert calls == 1
    assert cache.hits + cache.misses == 1




async def test_chunk_cache_versions_identity_and_zero_budget(tmp_path):
    cache = ChunkCache(tmp_path / "cache", max_bytes=1024**2, chunk_bytes=1024, min_free_bytes=0)
    first = cache.path_for(
        1,
        "a" * 64,
        0,
        0,
        version="v1",
        message_id=10,
        channel_id=20,
        document_id="doc",
        offset=0,
        part_length=1024,
    )
    second = cache.path_for(
        1,
        "a" * 64,
        0,
        0,
        version="v2",
        message_id=10,
        channel_id=20,
        document_id="doc",
        offset=0,
        part_length=1024,
    )
    assert first != second
    with pytest.raises(ValueError):
        cache.path_for(1, "", 0, 0)

    zero = ChunkCache(tmp_path / "zero", max_bytes=0, chunk_bytes=1024, min_free_bytes=0)
    calls = 0

    async def short_loader() -> bytes:
        nonlocal calls
        calls += 1
        return b"short"

    with pytest.raises(MissingPart):
        await zero.get(
            library_id=1,
            sha256="b" * 64,
            part_idx=0,
            chunk_idx=0,
            expected=10,
            loader=short_loader,
        )
    assert calls == 1
    assert zero.bypasses == 1
    assert not (tmp_path / "zero").exists()


def test_chunk_cache_guard_reserve_raises_min_free(tmp_path):
    cache = ChunkCache(
        tmp_path,
        max_bytes=1024**2,
        chunk_bytes=1024,
        min_free_bytes=100,
        guard_reserve_bytes=500,
    )
    assert cache.min_free_bytes == 500


def _seed(client):
    async def seed():
        db = client.app.state.db
        async with db.write() as session:
            account = Account(phone="+15550001", status="online")
            session.add(account)
            await session.flush()
            destination = Destination(
                account_id=account.id,
                channel_id=777001,
                access_hash=123456,
                title="Library channel",
                can_post=True,
                dismissed=False,
            )
            session.add(destination)
            await session.flush()
            library = Library(
                name="Test library",
                account_id=account.id,
                destination_id=destination.id,
                channel_id=777001,
                channel_access_hash=123456,
                channel_title="Library channel",
                verify_mode="sample",
            )
            session.add(library)
            await session.flush()
            return library.id

    return client.portal.call(seed)


def _set_library_root(client, library_id: int, root) -> None:
    async def update():
        db = client.app.state.db
        async with db.write() as session:
            row = await session.get(Library, library_id)
            row.root = str(root)
            row.writable = True
    client.portal.call(update)


def test_library_watch_settings_validate_root(client, admin, tmp_path):
    library_id = _seed(client)
    _set_library_root(client, library_id, tmp_path)
    headers = {"x-csrf-token": admin}
    inbox = tmp_path / "Inbox"
    saved = client.patch(
        f"/api/library/libraries/{library_id}",
        json={"watch_dir": str(inbox), "watch_enabled": True},
        headers=headers,
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["watch_dir"] == str(inbox.resolve())
    assert saved.json()["watch_enabled"] is True
    assert inbox.is_dir()

    outside = client.patch(
        f"/api/library/libraries/{library_id}",
        json={"watch_dir": str(tmp_path.parent / "outside")},
        headers=headers,
    )
    assert outside.status_code == 400
    same_as_root = client.patch(
        f"/api/library/libraries/{library_id}",
        json={"watch_dir": str(tmp_path)},
        headers=headers,
    )
    assert same_as_root.status_code == 400


def test_watch_source_crud(client, admin, tmp_path):
    library_id = _seed(client)
    _set_library_root(client, library_id, tmp_path)
    watch_root = tmp_path / "qb"
    watch_root.mkdir()
    client.app.state.settings.library_watch_roots = str(watch_root)
    root_id = scanner.root_id(watch_root)
    headers = {"x-csrf-token": admin}
    payload = {
        "root_id": root_id,
        "subpath": "",
        "label": "qBittorrent",
        "target_prefix": "Movies",
        "include_mode": "all",
        "recursive": True,
        "delete_after_upload": True,
        "settle_seconds": 0,
        "enabled": True,
    }
    created = client.post(
        f"/api/library/libraries/{library_id}/watch-sources",
        json=payload,
        headers=headers,
    )
    assert created.status_code == 201, created.text
    source = created.json()
    assert source["path"] == str(watch_root)
    assert source["root_id"] == root_id
    assert source["target_prefix"] == "Movies"
    assert source["include_mode"] == "all"
    assert source["completion_mode"] == "marker"

    async def dir_paths():
        async with client.app.state.db.read() as session:
            return set(
                (
                    await session.execute(
                        select(LibraryDir.rel_path).where(
                            LibraryDir.library_id == library_id
                        )
                    )
                ).scalars().all()
            )

    assert "Movies" in client.portal.call(dir_paths)

    listed = client.get(f"/api/library/libraries/{library_id}/watch-sources")
    assert listed.status_code == 200
    assert listed.json()["items"][0]["id"] == source["id"]

    duplicate = client.post(
        f"/api/library/libraries/{library_id}/watch-sources",
        json=payload,
        headers=headers,
    )
    assert duplicate.status_code == 409

    patched = client.patch(
        f"/api/library/watch-sources/{source['id']}",
        json={"label": "qB", "target_prefix": "TV", "enabled": False},
        headers=headers,
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["label"] == "qB"
    assert patched.json()["target_prefix"] == "TV"
    assert patched.json()["enabled"] is False
    assert "TV" in client.portal.call(dir_paths)

    deleted = client.delete(
        f"/api/library/watch-sources/{source['id']}", headers=headers
    )
    assert deleted.status_code == 200
    assert client.get(
        f"/api/library/libraries/{library_id}/watch-sources"
    ).json()["items"] == []


def test_remove_source_keeps_watch_dir(tmp_path):
    root = tmp_path
    inbox = root / "Inbox"
    nested = inbox / "nested"
    nested.mkdir(parents=True)
    source = nested / "note.md"
    source.write_text("hello")
    worker = jobs.LibraryWorker(
        settings=SimpleNamespace(library_watch_interval=20, library_max_scan_files=100, library_roots=[root]),
        db=None,
        runtimes=None,
        streamer=None,
        cache=None,
    )
    result = asyncio.run(worker._remove_source(root, "Inbox/nested/note.md", keep=inbox))
    assert result == "skipped"
    assert source.exists(), "cleanup without a verified file row must fail closed"
    assert nested.is_dir()
    assert inbox.is_dir()


def test_library_watch_tick_queues_settled_files(client, admin, tmp_path):
    library_id = _seed(client)
    _set_library_root(client, library_id, tmp_path)
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    (inbox / "note.md").write_text("hello")

    async def enable_watch():
        async with client.app.state.db.write() as session:
            session.add(
                LibraryWatchSource(
                    library_id=library_id,
                    path=str(inbox),
                    label="Inbox",
                    target_prefix="Movies",
                    include_mode="all",
                    recursive=True,
                    delete_after_upload=True,
                    completion_mode="settle",
                    settle_seconds=0,
                    enabled=True,
                    last_error="",
                )
            )

    client.portal.call(enable_watch)
    worker = jobs.LibraryWorker(
        settings=SimpleNamespace(
            library_watch_interval=20,
            library_watch_settle=0,
            library_watch_batch=50,
            library_watch_min_free_bytes=0,
            library_max_scan_files=100,
            library_roots=[tmp_path],
            watch_roots=[tmp_path],
        ),
        db=client.app.state.db,
        runtimes=None,
        streamer=None,
        cache=None,
    )
    client.portal.call(worker._watch_tick)  # first sighting records size/mtime
    stat = (inbox / "note.md").stat()
    (inbox / "note.md.tgcopy-done").write_text(
        json.dumps({"size": stat.st_size, "mtime_ns": stat.st_mtime_ns})
    )
    client.portal.call(worker._watch_tick)  # settled + claim -> queue

    async def queued():
        async with client.app.state.db.read() as session:
            return list((await session.execute(select(LibraryJob))).scalars().all())

    rows = client.portal.call(queued)
    assert len(rows) == 1
    assert rows[0].kind == "upload"
    assert rows[0].paths_json == ["Movies/note.md"]
    options = rows[0].options_json
    assert options["source"] == "watch"
    assert options["ephemeral"] is True
    assert options["source_id"] == 1
    assert options["watch_source_id"] == 1
    assert options["cleanup_policy"]["delete_after_upload"] is True
    assert options["cleanup_policy"]["completion_mode"] == "settle"
    assert options["cleanup_policy"]["watch_source_id"] == 1
    assert isinstance(options["cleanup_policy"]["captured_at"], int)


def test_library_watch_tick_scans_while_upload_job_active(client, admin, tmp_path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    (inbox / "note.md").write_text("hello")
    worker = _watch_worker(client, tmp_path, source_path=inbox)

    async def add_active_job():
        async with client.app.state.db.write() as session:
            library = (await session.execute(select(Library))).scalars().one()
            session.add(
                LibraryJob(
                    library_id=library.id,
                    kind="upload",
                    root=str(tmp_path),
                    paths_json=[],
                    options_json={},
                    status=jobs.LIB_JOB_RUNNING,
                    total=0,
                    bytes_total=0,
                )
            )

    client.portal.call(add_active_job)
    client.portal.call(worker._watch_tick)
    client.portal.call(worker._watch_tick)

    async def state():
        async with client.app.state.db.read() as session:
            source = (await session.execute(select(LibraryWatchSource))).scalars().one()
            files = list((await session.execute(select(LibraryFile))).scalars().all())
            job_rows = list((await session.execute(select(LibraryJob))).scalars().all())
            return source, files, job_rows

    source, files, job_rows = client.portal.call(state)
    assert source.last_scan_at is not None
    assert len(job_rows) == 1  # the active upload is not duplicated
    assert len(files) == 1
    assert files[0].rel_path == "Movies/note.md"
    assert files[0].status == "pending"


def test_watch_tick_keeps_recreated_source_without_cleanup_evidence(
    client, admin, tmp_path
):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    source = inbox / "note.md"
    source.write_text("hello")
    worker = _watch_worker(client, tmp_path, source_path=inbox)

    client.portal.call(worker._watch_tick)
    client.portal.call(worker._watch_tick)

    async def mark_done():
        async with client.app.state.db.write() as session:
            row = (await session.execute(select(LibraryFile))).scalars().one()
            stamp = jobs.now()
            job = LibraryJob(
                library_id=row.library_id,
                kind="upload",
                root=str(inbox),
                status=LIB_JOB_DONE,
                total=1,
                done=1,
                manifest_state="sent",
                created_at=stamp,
                updated_at=stamp,
            )
            session.add(job)
            await session.flush()
            row.status = LIB_FILE_DONE
            row.job_id = job.id
            row.source_deleted_at = jobs.now()
            return row.size, row.mtime_ns

    size, mtime_ns = client.portal.call(mark_done)
    source.unlink()
    source.write_text("hello")
    os.utime(source, ns=(mtime_ns, mtime_ns))
    assert source.stat().st_size == size
    # Cleanup now requires a producer completion claim, not just matching bytes.
    claim = source.stat()
    (inbox / "note.md.tgcopy-done").write_text(
        json.dumps({"size": claim.st_size, "mtime_ns": claim.st_mtime_ns})
    )

    # First tick re-arms cleanup; the second tick deletes the re-created copy.
    client.portal.call(worker._watch_tick)
    client.portal.call(worker._watch_tick)

    async def state():
        async with client.app.state.db.read() as session:
            row = (await session.execute(select(LibraryFile))).scalars().one()
            return row.source_deleted_at, row.cleanup_error

    deleted_at, cleanup_error = client.portal.call(state)
    assert source.exists(), "re-created source needs a fresh verified generation"
    assert deleted_at is None


def test_library_watch_tick_queues_pending_rows_after_active_job_finishes(
    client, admin, tmp_path
):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    (inbox / "note.md").write_text("hello")
    worker = _watch_worker(client, tmp_path, source_path=inbox)

    async def add_active_job():
        async with client.app.state.db.write() as session:
            library = (await session.execute(select(Library))).scalars().one()
            session.add(
                LibraryJob(
                    library_id=library.id,
                    kind="upload",
                    root=str(tmp_path),
                    paths_json=[],
                    options_json={},
                    status=jobs.LIB_JOB_RUNNING,
                    total=0,
                    bytes_total=0,
                )
            )

    client.portal.call(add_active_job)
    client.portal.call(worker._watch_tick)
    client.portal.call(worker._watch_tick)

    async def finish_active_job():
        async with client.app.state.db.write() as session:
            job = (await session.execute(select(LibraryJob))).scalars().one()
            job.status = jobs.LIB_JOB_DONE

    client.portal.call(finish_active_job)
    client.portal.call(worker._watch_tick)

    async def state():
        async with client.app.state.db.read() as session:
            job_rows = list(
                (await session.execute(select(LibraryJob).order_by(LibraryJob.id)))
                .scalars()
                .all()
            )
            files = list((await session.execute(select(LibraryFile))).scalars().all())
            return job_rows, files

    job_rows, files = client.portal.call(state)
    assert [job.status for job in job_rows] == [jobs.LIB_JOB_DONE, jobs.LIB_JOB_QUEUED]
    assert job_rows[1].paths_json == ["Movies/note.md"]
    assert len(files) == 1
    assert files[0].status == "pending"
    assert files[0].job_id == job_rows[1].id


def _watch_worker(client, tmp_path, *, source_path, completion_mode="atomic", **overrides):
    # Tests that are not about completion use atomic so they do not need a
    # claim file. The production/API default (marker) is asserted separately in
    # the watch-source API test.
    library_id = _seed(client)
    _set_library_root(client, library_id, tmp_path)

    async def enable_watch():
        async with client.app.state.db.write() as session:
            session.add(
                LibraryWatchSource(
                    library_id=library_id,
                    path=str(source_path),
                    label="Watch",
                    target_prefix="Movies",
                    include_mode="all",
                    recursive=True,
                    delete_after_upload=True,
                    completion_mode=completion_mode,
                    settle_seconds=0,
                    enabled=True,
                    last_error="",
                )
            )

    client.portal.call(enable_watch)
    settings = dict(
        library_watch_interval=20,
        library_watch_settle=0,
        library_watch_batch=50,
        library_watch_min_free_bytes=0,
        library_watch_drain_min_free_bytes=0,
        library_watch_max_staged_bytes=0,
        library_drain_roots=[],
        library_max_scan_files=100,
        library_roots=[tmp_path],
        watch_roots=[tmp_path],
    )
    settings.update(overrides)
    return jobs.LibraryWorker(
        settings=SimpleNamespace(**settings),
        db=client.app.state.db,
        runtimes=None,
        streamer=None,
        cache=None,
    )


def test_library_watch_tick_drains_below_ingress_watermark(
    client, admin, tmp_path, monkeypatch
):
    finish = tmp_path / "finish"
    finish.mkdir()
    (finish / "note.md").write_text("hello")
    worker = _watch_worker(
        client,
        tmp_path,
        source_path=finish,
        library_watch_min_free_bytes=12 * 1024**3,
        library_watch_drain_min_free_bytes=1 * 1024**3,
        drain_roots=[finish],
    )
    monkeypatch.setattr(
        jobs.shutil, "disk_usage", lambda _path: SimpleNamespace(free=2 * 1024**3)
    )
    client.portal.call(worker._watch_tick)
    client.portal.call(worker._watch_tick)

    async def queued():
        async with client.app.state.db.read() as session:
            return list((await session.execute(select(LibraryJob))).scalars().all())

    rows = client.portal.call(queued)
    assert len(rows) == 1
    assert rows[0].kind == "upload"


def test_library_watch_tick_stops_at_staged_limit(client, admin, tmp_path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    (inbox / "note.md").write_text("0123456789")
    worker = _watch_worker(
        client,
        tmp_path,
        source_path=inbox,
        library_watch_max_staged_bytes=5,
    )
    client.portal.call(worker._watch_tick)
    client.portal.call(worker._watch_tick)

    async def source_row():
        async with client.app.state.db.read() as session:
            return (await session.execute(select(LibraryWatchSource))).scalars().one()

    row = client.portal.call(source_row)
    assert "exceeds limit" in row.last_error

    async def queued():
        async with client.app.state.db.read() as session:
            return list((await session.execute(select(LibraryJob))).scalars().all())

    assert client.portal.call(queued) == []


def test_library_watch_tick_drain_ignores_staged_limit(client, admin, tmp_path):
    finish = tmp_path / "finish"
    finish.mkdir()
    (finish / "note.md").write_text("0123456789")
    worker = _watch_worker(
        client,
        tmp_path,
        source_path=finish,
        library_watch_max_staged_bytes=5,
        drain_roots=[finish],
    )
    client.portal.call(worker._watch_tick)
    client.portal.call(worker._watch_tick)

    async def source_row():
        async with client.app.state.db.read() as session:
            return (await session.execute(select(LibraryWatchSource))).scalars().one()

    row = client.portal.call(source_row)
    assert "exceeds limit" not in row.last_error

    async def queued():
        async with client.app.state.db.read() as session:
            return list((await session.execute(select(LibraryJob))).scalars().all())

    assert len(client.portal.call(queued)) == 1


def test_library_watch_tick_blocks_ingress_below_watermark(
    client, admin, tmp_path, monkeypatch
):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    (inbox / "note.md").write_text("hello")
    worker = _watch_worker(
        client,
        tmp_path,
        source_path=inbox,
        library_watch_min_free_bytes=12 * 1024**3,
    )
    monkeypatch.setattr(
        jobs.shutil, "disk_usage", lambda _path: SimpleNamespace(free=1 * 1024**3)
    )
    client.portal.call(worker._watch_tick)
    client.portal.call(worker._watch_tick)

    async def source_row():
        async with client.app.state.db.read() as session:
            return (await session.execute(select(LibraryWatchSource))).scalars().one()

    row = client.portal.call(source_row)
    assert "ingress" in row.last_error

    async def queued():
        async with client.app.state.db.read() as session:
            return list((await session.execute(select(LibraryJob))).scalars().all())

    assert client.portal.call(queued) == []


def test_library_delete_keeps_channel_when_requested(client, admin):
    library_id = _seed(client)
    response = client.delete(
        f"/api/library/libraries/{library_id}?delete_channel=false",
        headers={"x-csrf-token": admin},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "channel_deleted": False}
    assert client.get("/api/library/libraries").json()["items"] == []


def test_library_delete_removes_telegram_channel(client, admin, monkeypatch):
    library_id = _seed(client)
    called: list[tuple[int, int | None]] = []

    async def fake_delete(runtimes, row):
        called.append((row.channel_id, row.destination_id))

    monkeypatch.setattr(routes_library, "_delete_telegram_channel", fake_delete)
    response = client.delete(
        f"/api/library/libraries/{library_id}?delete_channel=true",
        headers={"x-csrf-token": admin},
    )
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "channel_deleted": True}
    assert called == [(777001, 1)]

    async def destination_count():
        async with client.app.state.db.read() as session:
            return (
                await session.execute(select(func.count()).select_from(Destination))
            ).scalar_one()

    assert client.portal.call(destination_count) == 0


def test_create_library_rejects_foreign_destination(client, admin, tmp_path):
    client.app.state.settings.library_import_roots = str(tmp_path)
    _seed(client)

    async def add_other():
        async with client.app.state.db.write() as session:
            other = Account(phone="<PHONE>", status="online")
            session.add(other)
            await session.flush()
            destination = Destination(
                account_id=other.id,
                channel_id=777002,
                access_hash=654321,
                title="Other account channel",
                can_post=True,
                dismissed=False,
            )
            session.add(destination)
            await session.flush()
            return other.id, destination.id

    other_id, other_destination = client.portal.call(add_other)
    response = client.post(
        "/api/library/libraries",
        json={
            "name": "Cross-account",
            "account_id": 1,
            "destination_id": other_destination,
        },
        headers={"x-csrf-token": admin},
    )
    assert response.status_code == 400, response.text
    assert "another account" in response.json()["detail"]
    assert other_id != 1


def test_library_runtime_rejects_account_mismatch():
    with pytest.raises(AccountMismatch):
        library_runtime({1: SimpleNamespace(account_id=2)}, 1)
    assert library_runtime({1: SimpleNamespace(account_id=1)}, 1).account_id == 1
    assert library_runtime({}, 1) is None


def test_library_api_and_token(client, admin):
    library_id = _seed(client)
    listed = client.get("/api/library/libraries")
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"][0]["name"] == "Test library"

    token = client.post(
        f"/api/library/libraries/{library_id}/token", headers={"x-csrf-token": admin}
    )
    assert token.status_code == 200, token.text
    secret = token.json()["token"]
    assert token.json()["username"] == "dav"

    stats = client.get(f"/api/library/libraries/{library_id}/stats")
    assert stats.status_code == 200, stats.text
    assert stats.json()["files"] == {}

    roots = client.get("/api/library/roots")
    assert roots.status_code == 200
    assert roots.json()["roots"]

    jobs = client.get(f"/api/library/jobs?library_id={library_id}")
    assert jobs.status_code == 200 and jobs.json()["items"] == []

    entries = client.get(f"/api/library/entries?library_id={library_id}")
    assert entries.status_code == 200 and entries.json()["total"] == 0

    # A fresh token is stored as a hash; the plaintext never comes back from the DB.
    async def token_hash():
        async with client.app.state.db.read() as session:
            row = await session.get(Library, library_id)
            return row.dav_token_hash

    assert client.portal.call(token_hash) == hashlib.sha256(secret.encode()).hexdigest()


def test_library_jobs_pagination_is_bounded_and_library_scoped(client, admin):
    library_id = _seed(client)

    async def seed_jobs():
        async with client.app.state.db.write() as session:
            stamp = jobs.now()
            for index in range(205):
                session.add(
                    LibraryJob(
                        library_id=library_id,
                        kind="upload",
                        root="/tmp/library",
                        status="done",
                        total=1,
                        done=1,
                        bytes_total=index,
                        bytes_done=index,
                        created_at=stamp,
                        updated_at=stamp,
                    )
                )
            await session.flush()

    client.portal.call(seed_jobs)

    first = client.get(f"/api/library/jobs?library_id={library_id}&limit=50")
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["total"] == 205
    assert body["limit"] == 50 and body["offset"] == 0
    assert len(body["items"]) == 50
    assert [row["id"] for row in body["items"]] == sorted(
        (row["id"] for row in body["items"]), reverse=True
    )

    last = client.get(f"/api/library/jobs?library_id={library_id}&limit=50&offset=200")
    assert last.status_code == 200, last.text
    assert len(last.json()["items"]) == 5
    assert last.json()["total"] == 205

    bounded = client.get(f"/api/library/jobs?library_id={library_id}&limit=999&offset=-4")
    assert bounded.status_code == 200, bounded.text
    assert bounded.json()["limit"] == 200
    assert bounded.json()["offset"] == 0
    assert len(bounded.json()["items"]) == 200

    empty = client.get("/api/library/jobs?library_id=999999")
    assert empty.status_code == 200, empty.text
    assert empty.json() == {"items": [], "total": 0, "limit": 50, "offset": 0}


def test_library_jobs_status_and_kind_filters(client, admin):
    library_id = _seed(client)
    statuses = ("done", "failed", "running", "queued", "paused", "cancelled")
    kinds = ("upload", "reindex", "verify", "cleanup", "import")

    async def seed_jobs():
        async with client.app.state.db.write() as session:
            stamp = jobs.now()
            session.add_all(
                [
                    LibraryJob(
                        library_id=library_id,
                        kind=kinds[index % len(kinds)],
                        root="/fixture",
                        status=statuses[index % len(statuses)],
                        total=1,
                        done=1,
                        created_at=stamp,
                        updated_at=stamp,
                    )
                    for index in range(137)
                ]
            )
            await session.flush()

    client.portal.call(seed_jobs)

    all_jobs = client.get(f"/api/library/jobs?library_id={library_id}&limit=1")
    assert all_jobs.status_code == 200, all_jobs.text
    assert all_jobs.json()["total"] == 137
    assert set(all_jobs.json()) == {"items", "total", "limit", "offset"}

    done_upload = client.get(
        f"/api/library/jobs?library_id={library_id}&status=done&kind=upload&limit=200"
    )
    assert done_upload.status_code == 200, done_upload.text
    body = done_upload.json()
    assert body["total"] == 5
    assert len(body["items"]) == 5
    assert all(row["status"] == "done" and row["kind"] == "upload" for row in body["items"])

    failed = client.get(f"/api/library/jobs?library_id={library_id}&status=failed&limit=200")
    assert failed.status_code == 200, failed.text
    assert failed.json()["total"] == 23
    assert all(row["status"] == "failed" for row in failed.json()["items"])

    verify = client.get(f"/api/library/jobs?library_id={library_id}&kind=verify&limit=200")
    assert verify.status_code == 200, verify.text
    assert verify.json()["total"] == 27
    assert all(row["kind"] == "verify" for row in verify.json()["items"])

    empty = client.get(
        f"/api/library/jobs?library_id={library_id}&status=cancelled&kind=import&limit=200"
    )
    assert empty.status_code == 200, empty.text
    assert empty.json()["total"] == 4
    assert len(empty.json()["items"]) == 4

    page = client.get(
        f"/api/library/jobs?library_id={library_id}&status=done&kind=upload&limit=2&offset=2"
    )
    assert page.status_code == 200, page.text
    assert page.json()["total"] == 5
    assert len(page.json()["items"]) == 2

    invalid_status = client.get(
        f"/api/library/jobs?library_id={library_id}&status=not-a-status"
    )
    assert invalid_status.status_code == 422, invalid_status.text
    invalid_kind = client.get(f"/api/library/jobs?library_id={library_id}&kind=not-a-kind")
    assert invalid_kind.status_code == 422, invalid_kind.text

    anchor = page.json()["items"][0]["id"]
    first = client.get(
        f"/api/library/jobs?library_id={library_id}&status=done&kind=upload&limit=2"
    )
    assert first.status_code == 200, first.text
    anchor = first.json()["items"][0]["id"]

    async def add_jobs():
        async with client.app.state.db.write() as session:
            stamp = jobs.now()
            session.add_all(
                [
                    LibraryJob(
                        library_id=library_id,
                        kind="upload",
                        root="/fixture",
                        status="done",
                        total=1,
                        done=1,
                        created_at=stamp,
                        updated_at=stamp,
                    ),
                    LibraryJob(
                        library_id=library_id,
                        kind="verify",
                        root="/fixture",
                        status="failed",
                        total=1,
                        done=0,
                        created_at=stamp,
                        updated_at=stamp,
                    ),
                ]
            )
            await session.flush()

    client.portal.call(add_jobs)
    frozen = client.get(
        f"/api/library/jobs?library_id={library_id}&status=done&kind=upload"
        f"&limit=2&offset=2&anchor_id={anchor}"
    )
    assert frozen.status_code == 200, frozen.text
    assert frozen.json()["total"] == 5
    assert len(frozen.json()["items"]) == 2
    assert all(row["id"] <= anchor for row in frozen.json()["items"])

    after = client.get(f"/api/library/jobs?library_id={library_id}&limit=1")
    assert after.status_code == 200, after.text
    assert after.json()["total"] == 139


def test_library_jobs_anchor_freezes_later_pages(client, admin):
    library_id = _seed(client)

    async def add_job():
        async with client.app.state.db.write() as session:
            stamp = jobs.now()
            row = LibraryJob(
                library_id=library_id,
                kind="upload",
                root="/tmp/library",
                status="done",
                total=1,
                done=1,
                created_at=stamp,
                updated_at=stamp,
            )
            session.add(row)
            await session.flush()
            return row.id

    ids = [client.portal.call(add_job) for _ in range(3)]
    first = client.get(f"/api/library/jobs?library_id={library_id}&limit=2")
    assert first.status_code == 200, first.text
    anchor = first.json()["items"][0]["id"]
    assert anchor == max(ids)

    newest = client.portal.call(add_job)
    second = client.get(
        f"/api/library/jobs?library_id={library_id}&limit=2&offset=2&anchor_id={anchor}"
    )
    assert second.status_code == 200, second.text
    body = second.json()
    assert body["total"] == 3
    assert [row["id"] for row in body["items"]] == [min(ids)]
    assert newest not in [row["id"] for row in body["items"]]


def test_library_job_by_id_and_not_found(client, admin):
    library_id = _seed(client)

    async def add_job():
        async with client.app.state.db.write() as session:
            stamp = jobs.now()
            row = LibraryJob(
                library_id=library_id,
                kind="upload",
                root="/tmp/library",
                status="done",
                total=1,
                done=1,
                created_at=stamp,
                updated_at=stamp,
            )
            session.add(row)
            await session.flush()
            return row.id

    job_id = client.portal.call(add_job)
    found = client.get(f"/api/library/jobs/{job_id}")
    assert found.status_code == 200, found.text
    assert found.json()["id"] == job_id

    missing = client.get("/api/library/jobs/999999")
    assert missing.status_code == 404, missing.text
    assert missing.json()["detail"] == "job not found"


def test_library_job_cleanup_receipt_is_read_only_and_bounded(client, admin, tmp_path):
    library_id = _seed(client)

    async def seed_jobs():
        db = client.app.state.db
        async with db.write() as session:
            stamp = jobs.now()
            source = LibraryWatchSource(
                library_id=library_id,
                path=str(tmp_path / "watch"),
                label="fixture",
                delete_after_upload=True,
            )
            session.add(source)
            await session.flush()
            complete = LibraryJob(
                library_id=library_id,
                kind="upload",
                root=str(tmp_path),
                status=LIB_JOB_DONE,
                total=2,
                done=2,
                manifest_state="sent",
                options_json={
                    "ephemeral": True,
                    "cleanup_policy": {"delete_after_upload": True, "completion_mode": "marker"},
                },
                created_at=stamp,
                updated_at=stamp,
            )
            mixed = LibraryJob(
                library_id=library_id,
                kind="upload",
                root=str(tmp_path),
                status="running",
                total=4,
                done=1,
                options_json={
                    "ephemeral": True,
                    "cleanup_policy": {"delete_after_upload": True, "completion_mode": "marker"},
                },
                created_at=stamp,
                updated_at=stamp,
            )
            session.add_all([complete, mixed])
            await session.flush()
            for index in range(2):
                session.add(
                    LibraryFile(
                        library_id=library_id,
                        job_id=complete.id,
                        rel_path=f"Movies/complete-{index}.mkv",
                        name=f"complete-{index}.mkv",
                        size=10,
                        status=LIB_FILE_DONE,
                        watch_source_id=source.id,
                        source_path=str(tmp_path / "watch" / f"complete-{index}.mkv"),
                        source_deleted_at=stamp,
                    )
                )
            session.add_all(
                [
                    LibraryFile(
                        library_id=library_id,
                        job_id=mixed.id,
                        rel_path="Movies/deleted.mkv",
                        name="deleted.mkv",
                        size=10,
                        status=LIB_FILE_DONE,
                        watch_source_id=source.id,
                        source_path=str(tmp_path / "watch" / "deleted.mkv"),
                        source_deleted_at=stamp,
                    ),
                    LibraryFile(
                        library_id=library_id,
                        job_id=mixed.id,
                        rel_path="Movies/waiting.mkv",
                        name="waiting.mkv",
                        size=10,
                        status=LIB_FILE_DONE,
                        watch_source_id=source.id,
                        source_path=str(tmp_path / "watch" / "waiting.mkv"),
                    ),
                    LibraryFile(
                        library_id=library_id,
                        job_id=mixed.id,
                        rel_path="Movies/failed.mkv",
                        name="failed.mkv",
                        size=10,
                        status=LIB_FILE_DONE,
                        watch_source_id=source.id,
                        source_path=str(tmp_path / "watch" / "failed.mkv"),
                        cleanup_error="permission denied",
                    ),
                    LibraryFile(
                        library_id=library_id,
                        job_id=mixed.id,
                        rel_path="Movies/unknown.mkv",
                        name="unknown.mkv",
                        size=10,
                        status=LIB_FILE_DONE,
                    ),
                ]
            )
            await session.flush()
            return complete.id, mixed.id

    complete_id, mixed_id = client.portal.call(seed_jobs)
    complete = client.get(f"/api/library/jobs/{complete_id}")
    assert complete.status_code == 200, complete.text
    assert complete.json()["cleanup"] == {
        "total": 2,
        "deleted": 2,
        "waiting_verification": 0,
        "waiting_cleanup": 0,
        "unknown": 0,
        "no_source": 0,
        "retained": 0,
        "policy_unknown": 0,
        "failed": 0,
        "state": "complete",
    }

    mixed = client.get(f"/api/library/jobs/{mixed_id}")
    assert mixed.status_code == 200, mixed.text
    receipt = mixed.json()["cleanup"]
    assert receipt["total"] == 4
    assert receipt["deleted"] == 1
    assert receipt["failed"] == 1
    assert receipt["waiting_verification"] == 1
    assert receipt["unknown"] == 1
    assert receipt["state"] == "failed"

    listed = client.get(f"/api/library/jobs?library_id={library_id}&limit=10")
    assert listed.status_code == 200, listed.text
    by_id = {row["id"]: row for row in listed.json()["items"]}
    assert by_id[mixed_id]["cleanup"]["total"] == 4
    assert "source_path" not in by_id[mixed_id]["cleanup"]

    stats = client.get(f"/api/library/libraries/{library_id}/stats")
    assert stats.status_code == 200, stats.text
    assert stats.json()["last_job"]["id"] == mixed_id
    assert stats.json()["last_job"]["cleanup"] == receipt


def test_library_job_cleanup_receipt_has_mutually_exclusive_categories(client, admin, tmp_path):
    library_id = _seed(client)

    async def seed_cross():
        db = client.app.state.db
        async with db.write() as session:
            stamp = jobs.now()
            delete_source = LibraryWatchSource(
                library_id=library_id,
                path=str(tmp_path / "delete"),
                label="delete",
                delete_after_upload=True,
            )
            keep_source = LibraryWatchSource(
                library_id=library_id,
                path=str(tmp_path / "keep"),
                label="keep",
                delete_after_upload=False,
            )
            session.add_all([delete_source, keep_source])
            await session.flush()
            cross = LibraryJob(
                library_id=library_id,
                kind="upload",
                root=str(tmp_path),
                status="running",
                total=7,
                done=2,
                options_json={
                    "ephemeral": True,
                    "cleanup_policy": {"delete_after_upload": True, "completion_mode": "marker"},
                },
                created_at=stamp,
                updated_at=stamp,
            )
            settled = LibraryJob(
                library_id=library_id,
                kind="upload",
                root=str(tmp_path),
                status=LIB_JOB_DONE,
                total=1,
                done=1,
                manifest_state="sent",
                options_json={
                    "ephemeral": True,
                    "cleanup_policy": {"delete_after_upload": True, "completion_mode": "marker"},
                },
                created_at=stamp,
                updated_at=stamp,
            )
            kept = LibraryJob(
                library_id=library_id,
                kind="upload",
                root=str(tmp_path),
                status=LIB_JOB_DONE,
                total=1,
                done=1,
                manifest_state="sent",
                options_json={
                    "ephemeral": True,
                    "cleanup_policy": {"delete_after_upload": False, "completion_mode": "marker"},
                },
                created_at=stamp,
                updated_at=stamp,
            )
            legacy = LibraryJob(
                library_id=library_id,
                kind="upload",
                root=str(tmp_path),
                status=LIB_JOB_DONE,
                total=1,
                done=1,
                manifest_state="sent",
                options_json={"ephemeral": True},
                created_at=stamp,
                updated_at=stamp,
            )
            session.add_all([cross, settled, kept, legacy])
            await session.flush()

            def row(rel: str, **extra):
                return LibraryFile(
                    library_id=library_id,
                    job_id=cross.id,
                    rel_path=f"Movies/{rel}",
                    name=rel,
                    size=10,
                    status=LIB_FILE_DONE,
                    **extra,
                )

            session.add_all(
                [
                    # Deleted wins even when the watch/path fields are already gone.
                    row("untracked-deleted.mkv", source_deleted_at=stamp),
                    # Failed wins over untracked; no watch/path is required for the error.
                    row("untracked-failed.mkv", cleanup_error="permission denied"),
                    # Tracked and waiting: neither deleted nor failed.
                    row(
                        "tracked-waiting.mkv",
                        watch_source_id=delete_source.id,
                        source_path=str(tmp_path / "delete" / "tracked-waiting.mkv"),
                    ),
                    # Current policy is the only evidence for retained.
                    row(
                        "current-retained.mkv",
                        watch_source_id=keep_source.id,
                        source_path=str(tmp_path / "keep" / "current-retained.mkv"),
                    ),
                    # Deleted/failed remain single-category even with a watch source.
                    row(
                        "tracked-deleted.mkv",
                        watch_source_id=delete_source.id,
                        source_path=str(tmp_path / "delete" / "tracked-deleted.mkv"),
                        source_deleted_at=stamp,
                    ),
                    row(
                        "tracked-failed.mkv",
                        watch_source_id=delete_source.id,
                        source_path=str(tmp_path / "delete" / "tracked-failed.mkv"),
                        cleanup_error="permission denied",
                    ),
                    # No watch and no path: split by the job's ephemeral policy.
                    row("untracked-unknown.mkv"),
                ]
            )
            session.add_all(
                [
                    LibraryFile(
                        library_id=library_id,
                        job_id=settled.id,
                        rel_path="Movies/settled-waiting.mkv",
                        name="settled-waiting.mkv",
                        size=10,
                        status=LIB_FILE_DONE,
                        watch_source_id=delete_source.id,
                        source_path=str(tmp_path / "delete" / "settled-waiting.mkv"),
                    ),
                    LibraryFile(
                        library_id=library_id,
                        job_id=kept.id,
                        rel_path="Movies/kept.mkv",
                        name="kept.mkv",
                        size=10,
                        status=LIB_FILE_DONE,
                        watch_source_id=keep_source.id,
                        source_path=str(tmp_path / "keep" / "kept.mkv"),
                    ),
                    LibraryFile(
                        library_id=library_id,
                        job_id=legacy.id,
                        rel_path="Movies/legacy.mkv",
                        name="legacy.mkv",
                        size=10,
                        status=LIB_FILE_DONE,
                        watch_source_id=delete_source.id,
                        source_path=str(tmp_path / "delete" / "legacy.mkv"),
                    ),
                ]
            )
            await session.flush()
            return cross.id, settled.id, kept.id, legacy.id

    cross_id, settled_id, kept_id, legacy_id = client.portal.call(seed_cross)
    response = client.get(f"/api/library/jobs/{cross_id}")
    assert response.status_code == 200, response.text
    receipt = response.json()["cleanup"]
    assert receipt == {
        "total": 7,
        "deleted": 2,
        "waiting_verification": 2,
        "waiting_cleanup": 0,
        "unknown": 1,
        "no_source": 0,
        "retained": 0,
        "policy_unknown": 0,
        "failed": 2,
        "state": "failed",
    }
    assert sum(
        receipt[key]
        for key in (
            "deleted",
            "waiting_verification",
            "waiting_cleanup",
            "unknown",
            "no_source",
            "retained",
            "policy_unknown",
            "failed",
        )
    ) == receipt["total"]

    settled = client.get(f"/api/library/jobs/{settled_id}")
    assert settled.status_code == 200, settled.text
    assert settled.json()["cleanup"]["waiting_cleanup"] == 1
    assert settled.json()["cleanup"]["waiting_verification"] == 0
    assert settled.json()["cleanup"]["state"] == "waiting_cleanup"

    kept = client.get(f"/api/library/jobs/{kept_id}")
    assert kept.status_code == 200, kept.text
    assert kept.json()["cleanup"]["retained"] == 1
    assert kept.json()["cleanup"]["state"] == "retained"

    legacy = client.get(f"/api/library/jobs/{legacy_id}")
    assert legacy.status_code == 200, legacy.text
    assert legacy.json()["cleanup"]["policy_unknown"] == 1
    assert legacy.json()["cleanup"]["waiting_cleanup"] == 0
    assert legacy.json()["cleanup"]["state"] == "historical_unknown"


def test_libraries_are_filtered_by_account(client, admin):
    first_id = _seed(client)

    async def add_second():
        async with client.app.state.db.write() as session:
            account = Account(phone="+15550199", status="online")
            session.add(account)
            await session.flush()
            destination = Destination(
                account_id=account.id,
                channel_id=777099,
                access_hash=999001,
                title="Second channel",
                can_post=True,
                dismissed=False,
            )
            session.add(destination)
            await session.flush()
            library = Library(
                name="Second library",
                account_id=account.id,
                destination_id=destination.id,
                channel_id=777099,
                channel_access_hash=999001,
                channel_title="Second channel",
                verify_mode="sample",
            )
            session.add(library)
            await session.flush()
            return account.id, library.id

    second_account, second_id = client.portal.call(add_second)

    first = client.get("/api/library/libraries?account_id=1")
    assert first.status_code == 200, first.text
    assert [row["id"] for row in first.json()["items"]] == [first_id]

    second = client.get(f"/api/library/libraries?account_id={second_account}")
    assert second.status_code == 200, second.text
    assert [row["id"] for row in second.json()["items"]] == [second_id]

    everything = client.get("/api/library/libraries")
    assert {row["id"] for row in everything.json()["items"]} == {first_id, second_id}


def test_webdav_range_and_propfind(client, admin):
    library_id = _seed(client)
    token = client.post(
        f"/api/library/libraries/{library_id}/token", headers={"x-csrf-token": admin}
    ).json()["token"]

    async def add_file():
        async with client.app.state.db.write() as session:
            session.add(
                LibraryFile(
                    library_id=library_id,
                    rel_path="movie.mp4",
                    name="movie.mp4",
                    media_kind="video",
                    size=5,
                    sha256="a" * 64,
                    status=LIB_FILE_DONE,
                    part_count=1,
                    mime="video/mp4",
                    parts_json=[],
                )
            )

    client.portal.call(add_file)

    async def fake_range(library, file_row, start, length):
        yield b"hello"[start : start + length]

    client.app.state.library_streamer.iter_range = fake_range

    auth = ("dav", token)
    unauth = client.get(f"/dav/{library_id}/movie.mp4")
    assert unauth.status_code == 401
    assert unauth.headers["www-authenticate"].startswith("Basic")

    full = client.get(f"/dav/{library_id}/movie.mp4", auth=auth)
    assert full.status_code == 200, full.text
    assert full.content == b"hello"
    assert full.headers["accept-ranges"] == "bytes"

    part = client.get(f"/dav/{library_id}/movie.mp4", headers={"Range": "bytes=1-3"}, auth=auth)
    assert part.status_code == 206
    assert part.content == b"ell"
    assert part.headers["content-range"] == "bytes 1-3/5"

    prop = client.request(
        "PROPFIND",
        f"/dav/{library_id}/",
        headers={"Depth": "1"},
        auth=auth,
    )
    assert prop.status_code == 207, prop.text
    assert "movie.mp4" in prop.text
    assert "getcontentlength" in prop.text

    put = client.put(f"/dav/{library_id}/movie.mp4", content=b"x", auth=auth)
    assert put.status_code == 403


def test_webdav_aggregate_mount(client, admin):
    first = _seed(client)

    async def add_second():
        async with client.app.state.db.write() as session:
            row = Library(
                name="Second library",
                account_id=1,
                channel_id=777002,
                channel_access_hash=123456,
                channel_title="Second channel",
                verify_mode="sample",
            )
            session.add(row)
            await session.flush()
            return row.id

    second = client.portal.call(add_second)

    status = client.get("/api/library/dav")
    assert status.status_code == 200
    assert status.json()["enabled"] is False
    assert status.json()["url"] == "/dav/"

    made = client.post("/api/library/dav-token", headers={"x-csrf-token": admin})
    assert made.status_code == 200, made.text
    global_token = made.json()["token"]
    assert made.json()["url"] == "/dav/"

    auth = ("dav", global_token)
    unauth = client.request("PROPFIND", "/dav/", headers={"Depth": "1"})
    assert unauth.status_code == 401

    # A single-library token must not unlock the aggregate root.
    single = client.post(
        f"/api/library/libraries/{first}/token", headers={"x-csrf-token": admin}
    ).json()["token"]
    single_root = client.request(
        "PROPFIND", "/dav/", headers={"Depth": "1"}, auth=("dav", single)
    )
    assert single_root.status_code == 401

    root = client.request("PROPFIND", "/dav/", headers={"Depth": "1"}, auth=auth)
    assert root.status_code == 207, root.text
    assert "Test library" in root.text
    assert "Second library" in root.text
    assert "/dav/Test%20library/" in root.text

    async def add_file():
        async with client.app.state.db.write() as session:
            session.add(
                LibraryFile(
                    library_id=first,
                    rel_path="movie.mp4",
                    name="movie.mp4",
                    media_kind="video",
                    size=5,
                    sha256="a" * 64,
                    status=LIB_FILE_DONE,
                    part_count=1,
                    mime="video/mp4",
                    parts_json=[],
                )
            )

    client.portal.call(add_file)

    async def fake_range(library, file_row, start, length):
        yield b"hello"[start : start + length]

    client.app.state.library_streamer.iter_range = fake_range
    by_name = client.get("/dav/Test%20library/movie.mp4", auth=auth)
    assert by_name.status_code == 200, by_name.text
    assert by_name.content == b"hello"

    removed = client.delete(
        f"/api/library/libraries/{second}?delete_channel=false",
        headers={"x-csrf-token": admin},
    )
    assert removed.status_code == 200, removed.text
    root2 = client.request("PROPFIND", "/dav/", headers={"Depth": "1"}, auth=auth)
    assert root2.status_code == 207
    assert "Second library" not in root2.text


def test_webdav_write_roundtrip(client, admin, tmp_path):
    from types import SimpleNamespace

    library_id = _seed(client)

    async def enable():
        async with client.app.state.db.write() as session:
            row = await session.get(Library, library_id)
            row.root = str(tmp_path)
            row.writable = True

    # Keep the worker out of the way: this test asserts the queue row, not upload.
    client.portal.call(client.app.state.library_worker.stop)
    client.app.state.settings.library_write_enabled = True

    deleted: list[int] = []

    class FakeClient:
        async def delete_messages(self, peer, ids):
            deleted.extend(ids)

    client.app.state.runtimes.get = lambda account_id: SimpleNamespace(client=FakeClient())
    client.portal.call(enable)

    token = client.post(
        f"/api/library/libraries/{library_id}/token", headers={"x-csrf-token": admin}
    ).json()["token"]
    auth = ("dav", token)

    put = client.put(
        f"/dav/{library_id}/Inbox/new.bin", content=b"hello", auth=auth
    )
    assert put.status_code == 201, put.text
    assert (tmp_path / "Inbox" / "new.bin").read_bytes() == b"hello"
    assert put.headers["x-tgcopy-job"]

    jobs = client.get(f"/api/library/jobs?library_id={library_id}").json()["items"]
    assert jobs[0]["kind"] == "upload"
    assert jobs[0]["paths"] == ["Inbox/new.bin"]

    made = client.request("MKCOL", f"/dav/{library_id}/Empty", auth=auth)
    assert made.status_code == 201, made.text
    prop = client.request(
        "PROPFIND", f"/dav/{library_id}/", headers={"Depth": "1"}, auth=auth
    )
    assert prop.status_code == 207
    assert "Empty" in prop.text

    moved = client.request(
        "MOVE",
        f"/dav/{library_id}/Inbox/new.bin",
        headers={"Destination": f"/dav/{library_id}/Inbox/moved.bin"},
        auth=auth,
    )
    assert moved.status_code == 201, moved.text
    assert not (tmp_path / "Inbox" / "new.bin").exists()
    assert (tmp_path / "Inbox" / "moved.bin").read_bytes() == b"hello"

    removed = client.delete(f"/dav/{library_id}/Inbox/moved.bin", auth=auth)
    assert removed.status_code == 204, removed.text
    assert not (tmp_path / "Inbox" / "moved.bin").exists()


def test_webdav_write_requires_library_flag(client, admin, tmp_path):
    library_id = _seed(client)

    async def set_root():
        async with client.app.state.db.write() as session:
            row = await session.get(Library, library_id)
            row.root = str(tmp_path)
            row.writable = False

    client.portal.call(set_root)
    client.app.state.settings.library_write_enabled = True
    token = client.post(
        f"/api/library/libraries/{library_id}/token", headers={"x-csrf-token": admin}
    ).json()["token"]
    response = client.put(f"/dav/{library_id}/x.bin", content=b"x", auth=("dav", token))
    assert response.status_code == 403


def _manifest_payload(rel_path: str, size: int, parts: list[dict]) -> bytes:
    import json

    return json.dumps(
        {
            "format": "tgcopy-library-manifest/1",
            "files": [
                {
                    "rel_path": rel_path,
                    "size": size,
                    "sha256": "a" * 64,
                    "mime": "video/mp4",
                    "parts": parts,
                }
            ],
        }
    ).encode()


def test_import_manifest_parses_and_normalises_parts():
    payload = _manifest_payload(
        "Movies/a.mp4",
        10,
        [
            {"idx": 1, "offset": 5, "length": 5, "message_id": 11},
            {"idx": 0, "offset": 0, "length": 5, "message_id": 10},
        ],
    )
    parsed = importer.parse_manifest(payload, source_id=99)
    assert parsed.errors == []
    assert len(parsed.files) == 1
    file = parsed.files[0]
    assert file.rel_path == "Movies/a.mp4"
    assert [part.idx for part in file.parts] == [0, 1]
    assert [part.offset for part in file.parts] == [0, 5]
    assert file.source_id == 99


def test_import_manifest_rejects_path_escape():
    payload = _manifest_payload(
        "../outside.mp4",
        5,
        [{"idx": 0, "offset": 0, "length": 5, "message_id": 10}],
    )
    parsed = importer.parse_manifest(payload)
    assert parsed.files == []
    assert parsed.errors


def test_import_caption_fallback_parses_parts():
    first = SimpleNamespace(
        id=10,
        caption=uploader.part_caption("Movies/a.mp4", 0, 2, 5, "b" * 64),
        document=SimpleNamespace(size=5),
    )
    second = SimpleNamespace(
        id=11,
        caption=uploader.part_caption("Movies/a.mp4", 1, 2, 5, "b" * 64),
        document=SimpleNamespace(size=5),
    )
    parsed = importer.parse_caption_messages([second, first])
    assert parsed.errors == []
    assert len(parsed.files) == 1
    assert parsed.files[0].size == 10
    assert [part.message_id for part in parsed.files[0].parts] == [10, 11]
    assert parsed.files[0].sha256 == ""


def test_import_merge_prefers_newest_manifest():
    old = importer.ImportFile("a.mp4", 5, "", "", (importer.ImportPart(0, 0, 5, 1),), source_id=10)
    new = importer.ImportFile("a.mp4", 6, "", "", (importer.ImportPart(0, 0, 6, 2),), source_id=20)
    merged = importer.merge_files([old, new])
    assert len(merged) == 1
    assert merged[0].size == 6


async def test_import_replace_file_index_is_idempotent(client):
    library_id = _seed(client)
    file = importer.ImportFile(
        "Movies/a.mp4",
        10,
        "a" * 64,
        "video/mp4",
        (
            importer.ImportPart(0, 0, 5, 100),
            importer.ImportPart(1, 5, 5, 101),
        ),
    )
    async with client.app.state.db.write() as session:
        first = await importer.replace_file_index(
            session, library_id=library_id, job_id=None, file=file
        )
    assert first == "done"
    async with client.app.state.db.read() as session:
        row = (
            await session.execute(
                select(LibraryFile).where(
                    LibraryFile.library_id == library_id,
                    LibraryFile.rel_path == "Movies/a.mp4",
                )
            )
        ).scalar_one()
        assert row.status == LIB_FILE_DONE
        assert row.part_count == 2
        assert row.message_ids == [100, 101]
        assert row.hash_provenance == "import_claim_unverified"
        assert row.cleanup_state == "retained"
        version = (
            await session.execute(
                select(LibraryFileVersion).where(LibraryFileVersion.file_id == row.id)
            )
        ).scalars().one()
        assert version.state == "current"
        assert version.hash_provenance == "import_claim_unverified"
        parts = list(
            (
                await session.execute(
                    select(LibraryPart).where(LibraryPart.file_id == row.id).order_by(LibraryPart.idx)
                )
            ).scalars()
        )
        assert [part.message_id for part in parts] == [100, 101]
    async with client.app.state.db.write() as session:
        second = await importer.replace_file_index(
            session, library_id=library_id, job_id=None, file=file
        )
    assert second == "skipped"


def test_import_api_queues_job(client, admin, tmp_path):
    library_id = _seed(client)
    _set_library_root(client, library_id, tmp_path)
    client.app.state.settings.library_import_roots = str(tmp_path)
    response = client.post(
        f"/api/library/libraries/{library_id}/import",
        json={"mode": "auto"},
        headers={"x-csrf-token": admin},
    )
    assert response.status_code == 201, response.text
    job = response.json()
    assert job["kind"] == "import"
    assert job["status"] == "queued"
    assert job["library_id"] == library_id


async def test_import_job_rebuilds_from_manifest(client, tmp_path):
    library_id = _seed(client)
    payload = _manifest_payload(
        "Movies/a.mp4",
        10,
        [
            {"idx": 0, "offset": 0, "length": 5, "message_id": 100},
            {"idx": 1, "offset": 5, "length": 5, "message_id": 101},
        ],
    )
    manifest = SimpleNamespace(id=500, document=SimpleNamespace(size=len(payload)))
    part_a = SimpleNamespace(id=100, chat_id=777001, document=SimpleNamespace(size=5))
    part_b = SimpleNamespace(id=101, chat_id=777001, document=SimpleNamespace(size=5))

    class FakeClient:
        async def iter_messages(self, peer, **kwargs):
            yield manifest

        async def iter_download(self, message, **kwargs):
            yield payload[:3]
            yield payload[3:]

        async def get_messages(self, peer, ids):
            return [message for message in (part_a, part_b) if message.id in ids]

    fake_runtime = SimpleNamespace(account_id=1, client=FakeClient())
    worker = jobs.LibraryWorker(
        settings=client.app.state.settings,
        db=client.app.state.db,
        runtimes=SimpleNamespace(get=lambda account_id: fake_runtime),
        streamer=None,
        cache=None,
    )
    async with client.app.state.db.write() as session:
        library = await session.get(Library, library_id)
        job = LibraryJob(
            library_id=library_id,
            kind="import",
            root=str(tmp_path),
            options_json={"mode": "manifest"},
            status=LIB_JOB_QUEUED,
        )
        session.add(job)
        await session.flush()
        job_id = job.id
        library_obj = library
    async with client.app.state.db.read() as session:
        job = await session.get(LibraryJob, job_id)
        library_obj = await session.get(Library, library_id)
    await worker._import_job(job, library_obj, tmp_path)
    await worker._finish_job(job_id)
    async with client.app.state.db.read() as session:
        row = (
            await session.execute(
                select(LibraryFile).where(
                    LibraryFile.library_id == library_id,
                    LibraryFile.rel_path == "Movies/a.mp4",
                )
            )
        ).scalar_one()
        job = await session.get(LibraryJob, job_id)
    assert row.status == LIB_FILE_DONE
    assert row.part_count == 2
    assert row.message_ids == [100, 101]
    assert job.status == "done"
    assert job.done == 1
    assert job.failed == 0


async def test_process_file_skips_done_file_before_missing_source(client, tmp_path):
    library_id = _seed(client)

    async def add_rows():
        async with client.app.state.db.write() as session:
            job = LibraryJob(
                library_id=library_id,
                kind="upload",
                root=str(tmp_path),
                options_json={"source": "watch"},
                status=LIB_JOB_QUEUED,
            )
            session.add(job)
            await session.flush()
            row = LibraryFile(
                library_id=library_id,
                job_id=job.id,
                rel_path="Movies/missing.mp4",
                name="missing.mp4",
                ext="mp4",
                media_kind="video",
                size=10,
                mtime_ns=1,
                status=LIB_FILE_DONE,
                part_count=1,
                message_ids=[123],
                parts_json=[
                    {
                        "idx": 0,
                        "offset": 0,
                        "length": 10,
                        "message_id": 123,
                        "status": "verified",
                    }
                ],
                source_path=str(tmp_path / "missing.mp4"),
                mime="video/mp4",
            )
            session.add(row)
            await session.flush()
            return job.id, row.id

    job_id, file_id = client.portal.call(add_rows)
    worker = jobs.LibraryWorker(
        settings=client.app.state.settings,
        db=client.app.state.db,
        runtimes=SimpleNamespace(get=lambda account_id: None),
        streamer=None,
        cache=None,
    )
    result = await worker._process_file(file_id, job_id, library_id, tmp_path)
    assert result == {"status": "skipped", "bytes": 0}
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, file_id)
    assert row.status == LIB_FILE_DONE
    assert row.error == ""


async def test_import_check_parts_detects_missing_message():
    file = importer.ImportFile(
        "a.mp4",
        10,
        "",
        "",
        (importer.ImportPart(0, 0, 5, 100), importer.ImportPart(1, 5, 5, 101)),
    )

    class FakeClient:
        async def get_messages(self, peer, ids):
            return [SimpleNamespace(id=100, document=SimpleNamespace(size=5))]

    error = await jobs.LibraryWorker._check_import_parts(None, FakeClient(), None, file)
    assert "missing part message 101" in error


def _mp4_box(name, payload=b""):
    return struct.pack(">I", 8 + len(payload)) + name + payload


def _valid_mp4(size=128 * 1024):
    head = _mp4_box(b"ftyp", b"isom" + struct.pack(">I", 512) + b"isomiso2")
    head += _mp4_box(b"moov", b"\x00" * 32)
    return head + struct.pack(">I", 0) + b"mdat" + b"\x00" * (size - len(head) - 8)


def _truncated_mp4(size=128 * 1024):
    head = _mp4_box(b"ftyp", b"isom" + struct.pack(">I", 512) + b"isomiso2")
    return head + struct.pack(">I", size * 4) + b"mdat" + b"\x00" * (size - len(head) - 8)


def test_watch_tick_quarantines_truncated_video(client, admin, tmp_path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    (inbox / "good.mp4").write_bytes(_valid_mp4())
    (inbox / "cut.mp4").write_bytes(_truncated_mp4())
    worker = _watch_worker(client, tmp_path, source_path=inbox)
    client.portal.call(worker._watch_tick)  # first sighting records size/mtime
    client.portal.call(worker._watch_tick)  # settled -> integrity gate

    async def state():
        async with client.app.state.db.read() as session:
            source = (await session.execute(select(LibraryWatchSource))).scalars().one()
            job_rows = list((await session.execute(select(LibraryJob))).scalars().all())
            return source, job_rows

    source, job_rows = client.portal.call(state)
    assert not (inbox / "cut.mp4").exists()
    quarantined = inbox / jobs.QUARANTINE_DIR / "cut.mp4.bad"
    assert quarantined.is_file()
    assert (inbox / "good.mp4").is_file()
    assert len(job_rows) == 1
    assert job_rows[0].paths_json == ["Movies/good.mp4"]
    assert source.last_error.startswith("quarantined truncated file(s)")
    assert "past EOF" in source.last_error


def test_watch_tick_keeps_uploading_when_integrity_is_off(client, admin, tmp_path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    (inbox / "cut.mp4").write_bytes(_truncated_mp4())
    worker = _watch_worker(
        client, tmp_path, source_path=inbox, library_watch_integrity="off"
    )
    client.portal.call(worker._watch_tick)
    client.portal.call(worker._watch_tick)

    async def queued():
        async with client.app.state.db.read() as session:
            return list((await session.execute(select(LibraryJob))).scalars().all())

    rows = client.portal.call(queued)
    assert len(rows) == 1
    assert rows[0].paths_json == ["Movies/cut.mp4"]


def test_webdav_saturated_slots_get_a_bounded_503(client, admin):
    """AUD-002: a full slot table must answer 503 instead of hanging the body."""
    library_id = _seed(client)
    token = client.post(
        f"/api/library/libraries/{library_id}/token", headers={"x-csrf-token": admin}
    ).json()["token"]

    async def add_file():
        async with client.app.state.db.write() as session:
            session.add(
                LibraryFile(
                    library_id=library_id,
                    rel_path="movie.mp4",
                    name="movie.mp4",
                    media_kind="video",
                    size=5,
                    sha256="a" * 64,
                    status=LIB_FILE_DONE,
                    part_count=1,
                    mime="video/mp4",
                    parts_json=[],
                )
            )

    client.portal.call(add_file)

    async def fake_range(library, file_row, start, length):
        yield b"hello"[start : start + length]

    client.app.state.library_streamer.iter_range = fake_range
    mount = next(
        route for route in client.app.routes
        if getattr(route, "name", None) == "library-dav"
    ).app
    slots = mount._stream_slots
    assert slots._value == 8
    auth = ("dav", token)
    previous = mount.settings.library_stream_slot_timeout
    mount.settings.library_stream_slot_timeout = 0.05
    held = [client.portal.call(slots.acquire) for _ in range(slots._value)]
    try:
        response = client.get(f"/dav/{library_id}/movie.mp4", auth=auth)
        assert response.status_code == 503, response.text
        assert response.headers["retry-after"] == "5"
        assert "too many concurrent streams" in response.text
        assert slots._value == 0, "a rejected request must not hold a slot"
    finally:
        for _ in held:
            client.portal.call(slots.release)
        mount.settings.library_stream_slot_timeout = previous

    served = client.get(f"/dav/{library_id}/movie.mp4", auth=auth)
    assert served.status_code == 200, served.text
    assert served.content == b"hello"
    assert slots._value == 8, "the slot must come back after the body is sent"


def test_completion_marker_blocks_without_a_claim(client, tmp_path):
    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    (inbox / "movie.mkv").write_bytes(b"bytes")
    worker = _watch_worker(
        client, tmp_path, source_path=inbox, completion_mode="marker", watch_completion="marker"
    )

    client.portal.call(worker._watch_tick)
    client.portal.call(worker._watch_tick)

    async def jobs_count():
        async with client.app.state.db.read() as session:
            return len(list((await session.execute(select(LibraryJob))).scalars().all()))

    assert client.portal.call(jobs_count) == 0


def test_completion_marker_with_matching_claim_queues_once(client, tmp_path):
    import json
    import os

    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    item = inbox / "movie.mkv"
    item.write_bytes(b"bytes")
    worker = _watch_worker(
        client, tmp_path, source_path=inbox, completion_mode="marker", watch_completion="marker"
    )
    client.portal.call(worker._watch_tick)
    stat = item.stat()
    (inbox / "movie.mkv.tgcopy-done").write_text(
        json.dumps({"size": stat.st_size, "mtime_ns": os.stat(item).st_mtime_ns})
    )
    client.portal.call(worker._watch_tick)
    client.portal.call(worker._watch_tick)

    async def state():
        async with client.app.state.db.read() as session:
            rows = list((await session.execute(select(LibraryJob))).scalars().all())
            return [(row.kind, row.paths_json) for row in rows]

    assert client.portal.call(state) == [("upload", ["Movies/movie.mkv"])]


def test_per_source_marker_blocks_even_when_the_global_mode_is_settle(client, tmp_path):
    import json
    import os

    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    item = inbox / "movie.mkv"
    item.write_bytes(b"bytes")
    worker = _watch_worker(
        client,
        tmp_path,
        source_path=inbox,
        completion_mode="marker",
        watch_completion="settle",
    )
    client.portal.call(worker._watch_tick)
    client.portal.call(worker._watch_tick)

    async def jobs_count():
        async with client.app.state.db.read() as session:
            return len(list((await session.execute(select(LibraryJob))).scalars().all()))

    assert client.portal.call(jobs_count) == 0
    stat = item.stat()
    (inbox / "movie.mkv.tgcopy-done").write_text(
        json.dumps({"size": stat.st_size, "mtime_ns": os.stat(item).st_mtime_ns})
    )
    client.portal.call(worker._watch_tick)
    client.portal.call(worker._watch_tick)
    assert client.portal.call(jobs_count) == 1


def test_completion_marker_copies_qb_origin_to_job(client, tmp_path):
    import json
    import os

    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    item = inbox / "movie.mkv"
    item.write_bytes(b"bytes")
    worker = _watch_worker(
        client, tmp_path, source_path=inbox, completion_mode="marker", watch_completion="marker"
    )
    client.portal.call(worker._watch_tick)
    stat = item.stat()
    current = os.stat(item)
    (inbox / "movie.mkv.tgcopy-done").write_text(
        json.dumps(
            {
                "kind": "qb-handoff",
                "name": item.name,
                "at": 1797000200.0,
                "torrent_hash": "a" * 40,
                "torrent_name": "Example.Release",
                "torrent_size": stat.st_size,
                "added_on": 1797000000,
                "completed_at": 1797000100,
                "size": stat.st_size,
                "mtime_ns": current.st_mtime_ns,
                "files": [
                    {
                        "path": item.name,
                        "size": current.st_size,
                        "mtime_ns": current.st_mtime_ns,
                        "dev": current.st_dev,
                        "ino": current.st_ino,
                    }
                ],
            }
        )
    )
    client.portal.call(worker._watch_tick)
    client.portal.call(worker._watch_tick)

    async def origin():
        async with client.app.state.db.read() as session:
            row = (await session.execute(select(LibraryJob))).scalars().first()
            assert row is not None
            dto = routes_library._job_out(row)
            return row.options_json.get("origin"), dto.get("origin")

    raw, dto = client.portal.call(origin)
    assert raw["torrent_hash"] == "a" * 40
    assert raw["torrent_hash_short"] == "a" * 12
    assert dto["kind"] == "qb-handoff"
    assert dto["torrent_hash_short"] == "a" * 12
    assert "torrent_hash" not in dto
    assert dto["torrent_name"] == "Example.Release"
    assert dto["handoff_at"] == 1797000200.0
    assert raw["covered_files"] == 1
    assert raw["total_files"] == 1


def test_amane_bundle_origin_only_covers_matched_files(client, tmp_path):
    import json
    import os

    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    video = inbox / "video.mkv"
    poster = inbox / "poster.jpg"
    video.write_bytes(b"video")
    poster.write_bytes(b"poster")
    files = []
    for path in (video, poster):
        current = os.stat(path)
        files.append(
            {
                "path": path.name,
                "size": current.st_size,
                "mtime_ns": current.st_mtime_ns,
                "dev": current.st_dev,
                "ino": current.st_ino,
            }
        )
    video_identity = files[0]
    marker = {
        "format": "tgcopy-bundle/1",
        "producer": "amane",
        "task_id": 52182,
        "source_task_id": 52176,
        "number": "DOKS-699",
        "library_id": 1,
        "task_started_at": 1797000000,
        "task_finished_at": 1797000300,
        "created_at": 1797000300,
        "bundle_identity": {"device": 1, "inode": 1},
        "files": files,
        "origin": {
            "kind": "qb-handoff",
            "torrent_hash": "b" * 40,
            "torrent_name": "DOKS-699",
            "torrent_size": 11,
            "added_on": 1797000000,
            "completed_at": 1797000100,
            "handoff_at": 1797000200.0,
            "covered_files": 1,
            "total_files": 2,
            "files": [video_identity],
        },
    }
    (inbox / ".tgcopy-done").write_text(json.dumps(marker))
    worker = _watch_worker(
        client, tmp_path, source_path=inbox, completion_mode="marker", watch_completion="marker"
    )
    client.portal.call(worker._watch_tick)
    client.portal.call(worker._watch_tick)

    async def job_origin():
        async with client.app.state.db.read() as session:
            row = (await session.execute(select(LibraryJob))).scalars().first()
            assert row is not None
            return row.options_json.get("origin"), int(row.total or 0)

    origin, total = client.portal.call(job_origin)
    assert total == 2
    assert origin["kind"] == "qb-handoff"
    assert origin["covered_files"] == 1
    assert origin["total_files"] == 2


def test_completion_marker_rejects_a_stale_claim(client, tmp_path):
    import json

    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    item = inbox / "movie.mkv"
    item.write_bytes(b"bytes")
    worker = _watch_worker(
        client, tmp_path, source_path=inbox, completion_mode="marker", watch_completion="marker"
    )
    client.portal.call(worker._watch_tick)
    (inbox / "movie.mkv.tgcopy-done").write_text(json.dumps({"size": 1, "mtime_ns": 1}))
    client.portal.call(worker._watch_tick)

    async def jobs_count():
        async with client.app.state.db.read() as session:
            return len(list((await session.execute(select(LibraryJob))).scalars().all()))

    assert client.portal.call(jobs_count) == 0


def test_cleanup_missing_bundle_removes_consumed_marker(client, tmp_path):
    import json

    inbox = tmp_path / "Inbox"
    bundle = inbox / "FC2-5022782"
    bundle.mkdir(parents=True)
    video = bundle / "video.mp4"
    (bundle / ".tgcopy-done").write_text(
        json.dumps(
            {
                "kind": "qb-handoff",
                "files": [{"path": "video.mp4", "size": 4, "mtime_ns": 123}],
            }
        )
    )
    worker = _watch_worker(client, tmp_path, source_path=inbox)

    assert client.portal.call(
        worker._cleanup_consumed_missing_claim, inbox, video, 4, 123
    )
    assert not (bundle / ".tgcopy-done").exists()
    assert not bundle.exists()


def test_cleanup_missing_single_file_removes_only_marker(client, tmp_path):
    import json

    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    video = inbox / "movie.mkv"
    (inbox / "movie.mkv.tgcopy-done").write_text(
        json.dumps({"size": 4, "mtime_ns": 123})
    )
    (inbox / "keep.txt").write_text("keep")
    worker = _watch_worker(client, tmp_path, source_path=inbox)

    assert client.portal.call(
        worker._cleanup_consumed_missing_claim, inbox, video, 4, 123
    )
    assert not (inbox / "movie.mkv.tgcopy-done").exists()
    assert (inbox / "keep.txt").read_text() == "keep"
    assert inbox.exists()


def test_cleanup_missing_marker_rejects_stale_claim(client, tmp_path):
    import json

    inbox = tmp_path / "Inbox"
    inbox.mkdir()
    video = inbox / "movie.mkv"
    marker = inbox / "movie.mkv.tgcopy-done"
    marker.write_text(json.dumps({"size": 999, "mtime_ns": 123}))
    worker = _watch_worker(client, tmp_path, source_path=inbox)

    assert not client.portal.call(
        worker._cleanup_consumed_missing_claim, inbox, video, 4, 123
    )
    assert marker.exists()


def test_library_jobs_page_scale_1200(client, admin):
    """PRODUCT-007 guardrail: one page stays bounded with 1,200 jobs."""
    library_id = _seed(client)

    async def seed_many():
        db = client.app.state.db
        async with db.write() as session:
            stamp = jobs.now()
            rows = [
                LibraryJob(
                    library_id=library_id,
                    kind="upload",
                    root="/fixture",
                    status=LIB_JOB_DONE,
                    total=1,
                    done=1,
                    manifest_state="sent",
                    created_at=stamp,
                    updated_at=stamp,
                )
                for _ in range(1200)
            ]
            session.add_all(rows)
            await session.flush()
            session.add_all(
                [
                    LibraryFile(
                        library_id=library_id,
                        job_id=row.id,
                        rel_path=f"Shows/{row.id}.mkv",
                        name=f"{row.id}.mkv",
                        size=1,
                        status=LIB_FILE_DONE,
                        source_deleted_at=stamp,
                    )
                    for row in rows
                ]
            )

    client.portal.call(seed_many)
    db = client.app.state.db
    statements: list[str] = []

    def count_statement(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(db.engine.sync_engine, "before_cursor_execute", count_statement)
    latencies: list[float] = []
    payload = None
    response_bytes = 0
    try:
        for _ in range(12):
            statements.clear()
            started = time.perf_counter()
            response = client.get(f"/api/library/jobs?library_id={library_id}&limit=50")
            latencies.append(time.perf_counter() - started)
            response_bytes = len(response.content)
            assert response.status_code == 200, response.text
            payload = response.json()
    finally:
        event.remove(db.engine.sync_engine, "before_cursor_execute", count_statement)
    assert payload is not None
    assert payload["total"] == 1200
    assert len(payload["items"]) == 50
    assert [row["id"] for row in payload["items"]] == sorted(
        (row["id"] for row in payload["items"]), reverse=True
    )
    ordered = sorted(latencies)
    p50 = ordered[len(ordered) // 2]
    p95 = ordered[min(len(ordered) - 1, int(len(ordered) * 0.95))]
    assert p95 < 2.0, f"p50={p50:.3f}s p95={p95:.3f}s"

    async def plan():
        async with db.read() as session:
            result = await session.execute(
                text(
                    "EXPLAIN QUERY PLAN SELECT * FROM library_jobs "
                    "WHERE library_id = :library_id ORDER BY id DESC LIMIT 50"
                ),
                {"library_id": library_id},
            )
            return [str(row[-1]) for row in result]

    plan_rows = client.portal.call(plan)
    assert len(statements) <= 4, statements
    print(
        f"PRODUCT-007 p50={p50 * 1000:.1f}ms p95={p95 * 1000:.1f}ms "
        f"bytes={response_bytes} queries={len(statements)} plan={plan_rows}"
    )


def test_archive_receipts_are_read_only_filterable_and_hide_paths(client, admin, tmp_path):
    library_id = _seed(client)
    fail_dir = tmp_path / "fail"
    (fail_dir / "PENDING-ONE").mkdir(parents=True)
    (fail_dir / "PENDING-ONE" / "pending.mp4").write_bytes(b"x" * 10)
    finish_dir = tmp_path / "finish"
    finish_dir.mkdir()

    async def seed_archive():
        db = client.app.state.db
        async with db.write() as session:
            stamp = jobs.now()
            fail_source = LibraryWatchSource(
                library_id=library_id,
                path=str(fail_dir),
                label="Scraper Fail",
                target_prefix="Fail",
                include_mode="video",
                recursive=True,
                delete_after_upload=True,
                completion_mode="atomic",
                last_error="/secret/host/path error",
            )
            finish_source = LibraryWatchSource(
                library_id=library_id,
                path=str(finish_dir),
                label="完成目录",
                target_prefix="Finish",
                include_mode="video",
                recursive=True,
                delete_after_upload=True,
                completion_mode="marker",
            )
            session.add_all([fail_source, finish_source])
            await session.flush()
            fail_job = LibraryJob(
                library_id=library_id,
                kind="upload",
                root=str(tmp_path),
                status=LIB_JOB_DONE,
                total=1,
                done=1,
                manifest_state="sent",
                options_json={
                    "ephemeral": True,
                    "source_id": fail_source.id,
                    "watch_source_id": fail_source.id,
                    "source_snapshot": {"id": fail_source.id, "role": "fail"},
                    "cleanup_policy": {"delete_after_upload": True, "completion_mode": "atomic"},
                },
                created_at=stamp,
                updated_at=stamp,
            )
            legacy_job = LibraryJob(
                library_id=library_id,
                kind="upload",
                root=str(tmp_path),
                status=LIB_JOB_DONE,
                total=1,
                done=1,
                manifest_state="sent",
                options_json={
                    "ephemeral": True,
                    "source_id": fail_source.id,
                    "watch_source_id": fail_source.id,
                },
                created_at=stamp,
                updated_at=stamp,
            )
            finish_job = LibraryJob(
                library_id=library_id,
                kind="upload",
                root=str(tmp_path),
                status=LIB_JOB_DONE,
                total=1,
                done=1,
                manifest_state="sent",
                options_json={
                    "ephemeral": True,
                    "source_id": finish_source.id,
                    "watch_source_id": finish_source.id,
                    "source_snapshot": {"id": finish_source.id, "role": "finish"},
                    "cleanup_policy": {"delete_after_upload": True, "completion_mode": "marker"},
                },
                created_at=stamp,
                updated_at=stamp,
            )
            orphan_job = LibraryJob(
                library_id=library_id,
                kind="upload",
                root=str(tmp_path),
                status=LIB_JOB_DONE,
                total=1,
                done=1,
                manifest_state="sent",
                options_json={
                    "ephemeral": True,
                    "source_id": 999,
                    "watch_source_id": 999,
                    "cleanup_policy": {"delete_after_upload": True, "completion_mode": "marker"},
                },
                created_at=stamp,
                updated_at=stamp,
            )
            failed_job = LibraryJob(
                library_id=library_id,
                kind="upload",
                root=str(tmp_path),
                status="failed",
                total=1,
                done=0,
                failed=1,
                manifest_state="none",
                options_json={
                    "ephemeral": True,
                    "source_id": fail_source.id,
                    "watch_source_id": fail_source.id,
                    "source_snapshot": {"id": fail_source.id, "role": "fail"},
                    "cleanup_policy": {"delete_after_upload": True, "completion_mode": "atomic"},
                },
                created_at=stamp,
                updated_at=stamp,
            )
            session.add_all([fail_job, legacy_job, finish_job, orphan_job, failed_job])
            await session.flush()

            def file(job_row, name, **extra):
                return LibraryFile(
                    library_id=library_id,
                    job_id=job_row.id,
                    rel_path=f"Fail/{name}",
                    name=name,
                    size=10,
                    status=LIB_FILE_DONE,
                    **extra,
                )

            session.add_all(
                [
                    file(
                        fail_job,
                        "done.mp4",
                        watch_source_id=fail_source.id,
                        source_path=str(fail_dir / "done.mp4"),
                        source_deleted_at=stamp,
                    ),
                    file(
                        legacy_job,
                        "legacy.mp4",
                        watch_source_id=fail_source.id,
                        source_path=str(fail_dir / "legacy.mp4"),
                    ),
                    file(
                        finish_job,
                        "finish.mp4",
                        watch_source_id=finish_source.id,
                        source_path=str(finish_dir / "finish.mp4"),
                        source_deleted_at=stamp,
                    ),
                    file(failed_job, "failed.mp4", watch_source_id=fail_source.id, cleanup_error="permission denied"),
                ]
            )
            await session.flush()
            return fail_job.id, legacy_job.id, finish_job.id, orphan_job.id, failed_job.id

    fail_job_id, legacy_job_id, finish_job_id, orphan_job_id, failed_job_id = client.portal.call(seed_archive)
    response = client.get(
        f"/api/library/libraries/{library_id}/archive-receipts?category=fail&hours=24&limit=50"
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["pending_files"] == 1
    assert body["pending_bytes"] == 10
    assert body["pending_state"] == "complete"
    assert body["pending_scan"]["state"] == "complete"
    assert body["query_complete"] is True
    assert body["total"] == 2
    by_id = {item["job"]["id"]: item for item in body["items"]}
    assert by_id[fail_job_id]["archive_state"] == "complete"
    assert by_id[fail_job_id]["job"]["cleanup"]["deleted"] == 1
    assert by_id[failed_job_id]["archive_state"] == "failed"
    assert "/secret/host/path" not in response.text
    assert str(tmp_path) not in response.text
    assert "source_path" not in response.text

    finish = client.get(
        f"/api/library/libraries/{library_id}/archive-receipts?category=finish&hours=24&limit=50"
    )
    assert finish.status_code == 200, finish.text
    finish_body = finish.json()
    assert finish_body["total"] == 1
    assert finish_body["items"][0]["job"]["id"] == finish_job_id
    assert finish_body["pending_files"] is None
    assert finish_body["pending_state"] == "unknown"

    unknown = client.get(
        f"/api/library/libraries/{library_id}/archive-receipts?category=unknown&hours=24&limit=50"
    )
    assert unknown.status_code == 200, unknown.text
    assert [item["job"]["id"] for item in unknown.json()["items"]] == [orphan_job_id, legacy_job_id]
    unknown_items = {item["job"]["id"]: item for item in unknown.json()["items"]}
    assert unknown_items[orphan_job_id]["source_exists"] is False
    assert unknown_items[legacy_job_id]["archive_state"] == "historical_unknown"
    assert unknown_items[legacy_job_id]["job"]["cleanup"]["policy_unknown"] == 1

    page = client.get(
        f"/api/library/libraries/{library_id}/archive-receipts?category=fail&hours=24&limit=1&offset=1"
    )
    assert page.status_code == 200, page.text
    assert page.json()["total"] == 2
    assert page.json()["shown"] == 1
    assert page.json()["truncated"] is True
    assert page.json()["has_more"] is False
    first_page = client.get(
        f"/api/library/libraries/{library_id}/archive-receipts?category=fail&hours=24&limit=1"
    )
    assert first_page.status_code == 200, first_page.text
    first_body = first_page.json()
    assert first_body["has_more"] is True
    assert first_body["next_anchor_id"] == first_body["items"][0]["job"]["id"]
    second_page = client.get(
        f"/api/library/libraries/{library_id}/archive-receipts?category=fail&hours=24&limit=1"
        f"&anchor_id={first_body['next_anchor_id']}"
    )
    assert second_page.status_code == 200, second_page.text
    assert second_page.json()["items"][0]["job"]["id"] < first_body["items"][0]["job"]["id"]

    assert client.get(f"/api/library/libraries/{library_id}/archive-receipts?hours=0").status_code == 422
    assert client.get(f"/api/library/libraries/{library_id}/archive-receipts?limit=51").status_code == 422
    mixed = client.get(
        f"/api/library/libraries/{library_id}/archive-receipts?anchor_id=1&offset=1"
    )
    assert mixed.status_code == 400


def _seed_search_rows(client, library_id: int):
    stamp = jobs.now()

    async def seed():
        db = client.app.state.db
        async with db.write() as session:
            job = LibraryJob(
                library_id=library_id,
                kind="upload",
                root="/fixture",
                status=LIB_JOB_DONE,
                total=1,
                done=1,
                created_at=stamp,
                finished_at=stamp,
                updated_at=stamp,
            )
            session.add(job)
            await session.flush()
            rows = [
                LibraryFile(
                    library_id=library_id, job_id=job.id, rel_path="Alpha/100%_done.mkv",
                    name="100%_done.mkv", ext=".mkv", media_kind="video", size=30,
                    status=LIB_FILE_DONE, uploaded_at=stamp, verified_at=stamp,
                ),
                LibraryFile(
                    library_id=library_id, job_id=job.id, rel_path="Alpha/100X_done.mkv",
                    name="100X_done.mkv", ext=".mkv", media_kind="video", size=10,
                    status=LIB_FILE_DONE, uploaded_at=stamp - timedelta(seconds=10),
                ),
                LibraryFile(
                    library_id=library_id, rel_path="Alpha/100%_other.mp4",
                    name="100%_other.mp4", ext=".mp4", media_kind="video", size=20,
                    status="failed", uploaded_at=stamp - timedelta(seconds=20),
                ),
                LibraryFile(
                    library_id=library_id, rel_path="中文/第01集.mp4",
                    name="第01集.mp4", ext=".mp4", media_kind="video", size=40,
                    status=LIB_FILE_DONE, uploaded_at=stamp - timedelta(seconds=30),
                ),
                LibraryFile(
                    library_id=library_id, rel_path="Docs/readme.txt",
                    name="readme.txt", ext=".txt", media_kind="other", size=5,
                    status=LIB_FILE_DONE, uploaded_at=stamp - timedelta(seconds=40),
                ),
                LibraryFile(
                    library_id=library_id, rel_path="Weird/a\\b.mkv",
                    name="a\\b.mkv", ext=".mkv", media_kind="video", size=7,
                    status=LIB_FILE_DONE, uploaded_at=stamp - timedelta(seconds=50),
                ),
                LibraryFile(
                    library_id=library_id, rel_path="Tombstone/hidden.mkv",
                    name="hidden.mkv", ext=".mkv", media_kind="video", size=99,
                    status=LIB_FILE_DONE, uploaded_at=stamp, deleted_at=stamp,
                ),
            ]
            session.add_all(rows)
            await session.flush()
            return job.id, rows[0].id, rows[-1].id

    return client.portal.call(seed)


def test_library_entries_search_filters_sort_detail_and_tombstones(client, admin):
    library_id = _seed(client)
    job_id, first_id, tombstone_id = _seed_search_rows(client, library_id)
    base = f"/api/library/entries?library_id={library_id}"

    body = client.get(f"{base}&q=100%25_done").json()
    assert body["total"] == 1
    assert [row["rel_path"] for row in body["items"]] == ["Alpha/100%_done.mkv"]
    assert body["items"][0]["job_id"] == job_id
    assert body["items"][0]["ext"] == ".mkv"

    assert client.get(f"{base}&q=100%25").json()["total"] == 2
    assert client.get(f"{base}&q=_").json()["total"] == 3
    assert client.get(f"{base}&q=%5C").json()["total"] == 1
    assert client.get(f"{base}&q=第01集").json()["total"] == 1
    assert client.get(f"{base}&q=mkv").json()["total"] == 3
    assert client.get(f"{base}&q=Tombstone").json()["total"] == 0

    other = client.get(f"{base}&media_kind=other").json()
    assert [row["rel_path"] for row in other["items"]] == ["Docs/readme.txt"]
    failed = client.get(f"{base}&status_filter=failed").json()
    assert [row["rel_path"] for row in failed["items"]] == ["Alpha/100%_other.mp4"]

    by_size = client.get(f"{base}&sort=size").json()["items"]
    assert by_size[0]["size"] == 40 and by_size[-1]["size"] == 5
    by_recent = client.get(f"{base}&sort=recent").json()["items"]
    assert by_recent[0]["rel_path"] == "Alpha/100%_done.mkv"
    by_name = client.get(f"{base}&sort=name").json()["items"]
    assert by_name[0]["rel_path"] == "Alpha/100%_done.mkv"

    page1 = client.get(f"{base}&limit=2&offset=0").json()
    page2 = client.get(f"{base}&limit=2&offset=2").json()
    page3 = client.get(f"{base}&limit=2&offset=4").json()
    assert page1["total"] == 6
    ids = [row["id"] for page in (page1, page2, page3) for row in page["items"]]
    assert len(ids) == 6 and len(set(ids)) == 6
    assert tombstone_id not in ids

    detail = client.get(f"/api/library/entries/{first_id}?library_id={library_id}")
    assert detail.status_code == 200
    body = detail.json()
    assert body["job_id"] == job_id
    assert "sha256" not in body and "error" not in body
    assert "error_category" in body and "checksum_available" in body
    assert client.get(f"/api/library/entries/{first_id}").status_code == 422
    async def make_other_library():
        db = client.app.state.db
        async with db.write() as session:
            first = await session.get(Library, library_id)
            other = Library(
                name="Other library",
                account_id=first.account_id,
                destination_id=first.destination_id,
                channel_id=first.channel_id,
                channel_access_hash=first.channel_access_hash,
                channel_title=first.channel_title,
                verify_mode="sample",
            )
            session.add(other)
            await session.flush()
            return other.id

    other_library = client.portal.call(make_other_library)
    assert client.get(f"/api/library/entries/{first_id}?library_id={other_library}").status_code == 404
    assert client.get(f"/api/library/entries/{tombstone_id}?library_id={library_id}").status_code == 404

    assert client.get(f"{base}&q={'x' * 129}").status_code == 422
    assert client.get(f"{base}&limit=501").status_code == 422


def test_library_entries_16k_search_is_bounded(client, admin):
    library_id = _seed(client)

    async def seed_many():
        db = client.app.state.db
        async with db.write() as session:
            rows = [
                {
                    "library_id": library_id,
                    "rel_path": f"Bulk/needle_{i:05d}.mkv",
                    "name": f"needle_{i:05d}.mkv",
                    "ext": ".mkv",
                    "media_kind": "video" if i % 5 else "other",
                    "size": i + 1,
                    "status": LIB_FILE_DONE,
                }
                for i in range(16000)
            ]
            await session.execute(insert(LibraryFile), rows)
            await session.commit()

    client.portal.call(seed_many)
    started = time.monotonic()
    body = client.get(
        f"/api/library/entries?library_id={library_id}&q=needle_00042&limit=100"
    ).json()
    elapsed = time.monotonic() - started
    assert body["total"] == 1
    assert body["items"][0]["name"] == "needle_00042.mkv"
    assert elapsed < 5.0
    literal = client.get(f"/api/library/entries?library_id={library_id}&q=%25").json()
    assert literal["total"] == 0
    assert client.get(f"/api/library/entries?library_id={library_id}&limit=100").json()["total"] == 16000


def _seed_lifecycle_job(client, library_id: int, *, options: dict, finished: bool = True) -> int:
    stamp = jobs.now()

    async def seed():
        db = client.app.state.db
        async with db.write() as session:
            row = LibraryJob(
                library_id=library_id,
                kind="upload",
                root="/private/root",
                status=LIB_JOB_DONE if finished else LIB_JOB_QUEUED,
                total=1,
                done=1 if finished else 0,
                manifest_state="sent" if finished else "pending",
                manifest_message_id=901 if finished else None,
                options_json=options,
                created_at=stamp,
                started_at=stamp,
                finished_at=stamp if finished else None,
                updated_at=stamp,
            )
            session.add(row)
            await session.flush()
            session.add(
                LibraryFile(
                    library_id=library_id,
                    job_id=row.id,
                    rel_path=f"Private/secret-name-{row.id}.mkv",
                    name="secret-name.mkv",
                    ext=".mkv",
                    media_kind="video",
                    size=10,
                    status=LIB_FILE_DONE,
                    source_path="/private/source/secret-name.mkv",
                    source_deleted_at=stamp,
                )
            )
            await session.flush()
            return row.id

    return client.portal.call(seed)


def test_job_lifecycle_uses_same_generation_and_hides_private_fields(client, admin, tmp_path, monkeypatch):
    library_id = _seed(client)
    torrent_hash = "a" * 40
    added_on = 1_700_000_000
    job_id = _seed_lifecycle_job(
        client,
        library_id,
        options={
            "ephemeral": True,
            "origin": {
                "kind": "qb-handoff",
                "torrent_hash": torrent_hash,
                "torrent_hash_short": torrent_hash[:12],
                "torrent_name": "secret-name.mkv",
                "torrent_size": 10,
                "added_on": added_on,
                "completed_at": added_on + 100,
                "handoff_at": added_on + 200,
                "covered_files": 1,
                "total_files": 1,
                "amane_task_id": 52035,
                "amane_source_task_id": 52033,
                "amane_library_id": 1,
                "amane_task_finished_at": added_on + 250,
            },
            "cleanup_policy": {"delete_after_upload": True},
        },
    )
    snapshot = tmp_path / "lifecycle.json"
    snapshot.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "generated_at": int(time.time()),
                "coverage_start": added_on,
                "jobs": [
                    {
                        "job_id": job_id,
                        "torrent_hash": torrent_hash,
                        "torrent_hash_short": torrent_hash[:12],
                        "generation": added_on,
                        "accepted_at": added_on,
                        "probe_at": added_on + 10,
                        "completed_at": added_on + 100,
                        "handoff_at": added_on + 200,
                        "organize": {
                            "state": "confirmed",
                            "evidence": "amane-task-links",
                            "at": added_on + 150,
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(routes_library, "LIFECYCLE_SNAPSHOT_PATH", snapshot)
    response = client.get(f"/api/library/jobs/{job_id}/lifecycle")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["snapshot_state"] == "fresh"
    assert body["origin"] == "qb-handoff"
    assert body["hash_short"] == torrent_hash[:12]
    assert torrent_hash not in response.text
    assert "secret-name" not in response.text
    assert "/private" not in response.text
    stages = {stage["key"]: stage for stage in body["stages"]}
    for key in (
        "accepted",
        "probe",
        "completed",
        "handoff",
        "organize",
        "job_created",
        "upload",
        "manifest",
        "cleanup",
    ):
        assert stages[key]["state"] == "confirmed", (key, stages[key])
    assert stages["accepted"]["evidence"] == "monitor-ledger"
    assert stages["organize"]["evidence"] == "amane-task-links"


def test_job_lifecycle_degrades_stale_missing_and_mismatched_generation(client, admin, tmp_path, monkeypatch):
    library_id = _seed(client)
    torrent_hash = "b" * 40
    added_on = 1_700_000_100
    job_id = _seed_lifecycle_job(
        client,
        library_id,
        options={
            "ephemeral": True,
            "origin": {
                "kind": "qb-handoff",
                "torrent_hash": torrent_hash,
                "torrent_hash_short": torrent_hash[:12],
                "torrent_size": 10,
                "added_on": added_on,
                "completed_at": added_on + 100,
                "handoff_at": added_on + 200,
                "covered_files": 1,
                "total_files": 1,
                "amane_task_id": 52035,
                "amane_source_task_id": 52033,
            },
        },
    )
    snapshot = tmp_path / "lifecycle.json"

    def write(generation: int, generated_at: int) -> None:
        snapshot.write_text(
            json.dumps(
                {
                    "schema_version": 1,
                    "generated_at": generated_at,
                    "coverage_start": added_on,
                    "jobs": [
                        {
                            "job_id": job_id,
                            "torrent_hash": torrent_hash,
                            "torrent_hash_short": torrent_hash[:12],
                            "generation": generation,
                            "accepted_at": added_on,
                            "probe_at": added_on + 10,
                            "organize": {
                                "state": "confirmed",
                                "evidence": "amane-task-links",
                                "at": added_on + 50,
                            },
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

    monkeypatch.setattr(routes_library, "LIFECYCLE_SNAPSHOT_PATH", snapshot)
    write(added_on, int(time.time()) - 1000)
    stale = client.get(f"/api/library/jobs/{job_id}/lifecycle").json()
    assert stale["snapshot_state"] == "stale"
    stale_stages = {stage["key"]: stage for stage in stale["stages"]}
    assert stale_stages["accepted"]["state"] == "stale"
    assert stale_stages["probe"]["state"] == "stale"
    assert stale_stages["organize"]["state"] == "stale"
    # Job-origin completion/handoff remain same-generation evidence even when
    # the monitor snapshot is stale.
    assert stale_stages["completed"]["state"] == "confirmed"
    assert stale_stages["handoff"]["state"] == "confirmed"

    write(added_on + 1, int(time.time()))
    missing = client.get(f"/api/library/jobs/{job_id}/lifecycle").json()
    assert missing["snapshot_state"] == "missing"
    missing_stages = {stage["key"]: stage for stage in missing["stages"]}
    assert missing_stages["accepted"]["state"] == "unknown"
    assert missing_stages["probe"]["state"] == "unknown"
    assert missing_stages["organize"]["state"] == "unknown"


def test_job_lifecycle_ambiguous_and_ordinary_origins(client, admin, tmp_path, monkeypatch):
    library_id = _seed(client)
    monkeypatch.setattr(routes_library, "LIFECYCLE_SNAPSHOT_PATH", tmp_path / "absent.json")
    ambiguous_id = _seed_lifecycle_job(
        client, library_id, options={"origin": {"kind": "ambiguous", "count": 2}}
    )
    ordinary_id = _seed_lifecycle_job(client, library_id, options={"ephemeral": True})
    ambiguous = client.get(f"/api/library/jobs/{ambiguous_id}/lifecycle").json()
    assert ambiguous["snapshot_state"] == "not_applicable"
    assert ambiguous["origin"] == "ambiguous"
    assert {stage["key"]: stage["state"] for stage in ambiguous["stages"]}["accepted"] == "ambiguous"
    ordinary = client.get(f"/api/library/jobs/{ordinary_id}/lifecycle").json()
    assert ordinary["snapshot_state"] == "not_applicable"
    assert ordinary["origin"] == "none"
    ordinary_states = {stage["key"]: stage["state"] for stage in ordinary["stages"]}
    assert ordinary_states["accepted"] == "not_applicable"
    assert ordinary_states["organize"] == "not_applicable"
    assert ordinary_states["upload"] == "confirmed"
    watch_id = _seed_lifecycle_job(
        client, library_id, options={"source": "watch", "watch_source_id": 3}
    )
    watch = client.get(f"/api/library/jobs/{watch_id}/lifecycle").json()
    assert watch["snapshot_state"] == "missing"
    assert watch["origin"] == "unknown"
    watch_states = {stage["key"]: stage["state"] for stage in watch["stages"]}
    assert watch_states["accepted"] == "unknown"
    assert watch_states["organize"] == "unknown"
    assert "下载来源" in " ".join(watch["notes"])


def test_job_lifecycle_keeps_independent_aman_identity(client, admin, tmp_path, monkeypatch):
    library_id = _seed(client)
    monkeypatch.setattr(routes_library, "LIFECYCLE_SNAPSHOT_PATH", tmp_path / "absent.json")
    job_id = _seed_lifecycle_job(
        client,
        library_id,
        options={
            "source": "watch",
            "watch_source_id": 3,
            "origin": {
                "kind": "amane-bundle",
                "amane_task_id": 52182,
                "amane_source_task_id": 52176,
                "amane_library_id": 1,
                "amane_task_finished_at": 1700000300,
                "covered_files": 2,
                "total_files": 2,
            },
        },
    )
    body = client.get(f"/api/library/jobs/{job_id}/lifecycle").json()
    assert body["origin"] == "amane-bundle"
    assert body["snapshot_state"] == "not_applicable"
    stages = {stage["key"]: stage for stage in body["stages"]}
    for key in ("accepted", "probe", "completed", "handoff", "organize"):
        assert stages[key]["state"] == "unknown"
        assert stages[key]["evidence"] == "amane-identity"
    assert stages["job_created"]["state"] == "confirmed"
    assert "独立 Amane 身份" in " ".join(body["notes"])
    assert "secret-name" not in json.dumps(body)


def test_job_lifecycle_requires_auth(client, admin):
    response = client.get("/api/library/jobs/999999/lifecycle")
    assert response.status_code == 404


def test_scan_source_report_counts_non_media_entries_and_marks_truncated(tmp_path):
    root = tmp_path / "fail"
    root.mkdir()
    (root / "movie.mp4").write_bytes(b"x" * 10)
    for index in range(20):
        (root / f"note-{index}.txt").write_text("not media")
    outside = tmp_path / "outside.mp4"
    outside.write_bytes(b"x" * 10)
    (root / "link.mp4").symlink_to(outside)
    if hasattr(os, "mkfifo"):
        os.mkfifo(root / "pipe.mp4")

    bounded = scanner.scan_source_report(root, include_mode="video", max_entries=5)
    assert bounded.entries_seen == 5
    assert bounded.truncated is True
    assert bounded.complete is False
    assert len(bounded.items) <= 1

    full = scanner.scan_source_report(root, include_mode="video", max_entries=100)
    assert full.complete is True
    assert full.truncated is False
    assert full.entries_seen == 23
    assert [item.rel_path for item in full.items] == ["movie.mp4"]

    missing = scanner.scan_source_report(tmp_path / "absent", include_mode="video")
    assert missing.root_state == "missing"
    assert missing.complete is False
    assert missing.items == ()


def test_scan_source_report_file_limit_and_read_error(tmp_path, monkeypatch):
    root = tmp_path / "fail"
    root.mkdir()
    (root / "one.mp4").write_bytes(b"x" * 10)
    (root / "two.mp4").write_bytes(b"x" * 10)
    limited = scanner.scan_source_report(root, include_mode="video", max_files=1)
    assert len(limited.items) == 1
    assert limited.truncated is True
    assert limited.complete is False

    real_scandir = os.scandir

    def fail_for(directory):
        if Path(directory).name == "broken":
            raise PermissionError("denied")
        return real_scandir(directory)

    broken = root / "broken"
    broken.mkdir()
    monkeypatch.setattr(scanner.os, "scandir", fail_for)
    report = scanner.scan_source_report(root, include_mode="video", max_entries=100)
    assert report.errors >= 1
    assert report.complete is False
    assert report.root_state == "ok"


def test_source_roles_are_exact_and_labels_are_sanitized():
    assert source_roles.source_category("/mnt/gx/complete/fail") == "fail"
    assert source_roles.source_category("/mnt/gx/complete/finish") == "finish"
    assert source_roles.source_category("/mnt/gx/complete/failover") == "other"
    assert source_roles.source_category("/mnt/gx/complete/finished") == "other"
    assert source_roles.source_category("/mnt/gx/complete/other", label="失败") == "fail"
    assert source_roles.source_category("/mnt/gx/complete/other", label="Scraper Finish") == "finish"
    assert source_roles.safe_source_label("/secret/path", 4) == "自动源 #4"
    assert source_roles.safe_source_label("magnet:?xt=urn:btih:abc", 5) == "自动源 #5"
    assert source_roles.safe_source_label("line\nbreak", 6) == "line break"
    assert len(source_roles.safe_source_label("x" * 200, 7)) <= 64
    assert source_roles.safe_source_label("x" * 200, 7).endswith("…")


def test_archive_receipts_paginate_beyond_500_with_db_filters(client, admin, tmp_path):
    library_id = _seed(client)
    fail_dir = tmp_path / "fail"
    fail_dir.mkdir()
    finish_dir = tmp_path / "finish"
    finish_dir.mkdir()

    async def seed():
        db = client.app.state.db
        async with db.write() as session:
            stamp = jobs.now()
            fail = LibraryWatchSource(
                library_id=library_id,
                path=str(fail_dir),
                label="Fail",
                target_prefix="Fail",
                include_mode="video",
                delete_after_upload=True,
                completion_mode="atomic",
            )
            finish = LibraryWatchSource(
                library_id=library_id,
                path=str(finish_dir),
                label="Finish",
                target_prefix="Finish",
                include_mode="video",
                delete_after_upload=True,
                completion_mode="marker",
            )
            session.add_all([fail, finish])
            await session.flush()
            rows = []
            for index in range(520):
                source = fail if index % 2 == 0 else finish
                role = "fail" if index % 2 == 0 else "finish"
                rows.append(
                    LibraryJob(
                        library_id=library_id,
                        kind="upload",
                        root=str(tmp_path),
                        status=LIB_JOB_DONE,
                        total=1,
                        done=1,
                        manifest_state="sent",
                        options_json={
                            "ephemeral": True,
                            "source_id": source.id,
                            "watch_source_id": source.id,
                            "source_snapshot": {"id": source.id, "role": role},
                        },
                        created_at=stamp,
                        updated_at=stamp,
                    )
                )
            session.add_all(rows)
            await session.flush()
            return fail.id

    fail_id = client.portal.call(seed)
    first = client.get(
        f"/api/library/libraries/{library_id}/archive-receipts?category=fail&hours=24&limit=50"
    )
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["total"] == 260
    assert body["shown"] == 50
    assert body["has_more"] is True
    assert body["query_complete"] is True
    assert body["next_anchor_id"] is not None
    second = client.get(
        f"/api/library/libraries/{library_id}/archive-receipts?category=fail&hours=24&limit=50"
        f"&anchor_id={body['next_anchor_id']}&source_id={fail_id}"
    )
    assert second.status_code == 200, second.text
    second_body = second.json()
    assert second_body["total"] == 260
    assert all(item["source_id"] == fail_id for item in second_body["items"])
    assert all(item["job"]["id"] < body["next_anchor_id"] for item in second_body["items"])
    assert all(item["source_category"] == "fail" for item in second_body["items"])


def test_archive_cache_is_lru_and_inflight_tokens_are_owned():
    routes_library._ARCHIVE_CACHE.clear()
    routes_library._ARCHIVE_INFLIGHT.clear()
    try:
        key = (1, "/fixture", "video", True)
        first = object()
        second = object()
        routes_library._ARCHIVE_INFLIGHT[key] = first
        routes_library._archive_clear_inflight(key, second)
        assert key in routes_library._ARCHIVE_INFLIGHT
        routes_library._archive_clear_inflight(key, first)
        assert key not in routes_library._ARCHIVE_INFLIGHT

        for i in range(70):
            routes_library._archive_cache_put((i, "/fixture", "video", True), {"pending_as_of": i})
        assert len(routes_library._ARCHIVE_CACHE) == routes_library.ARCHIVE_PENDING_CACHE_ENTRIES
        assert (0, "/fixture", "video", True) not in routes_library._ARCHIVE_CACHE
        assert (69, "/fixture", "video", True) in routes_library._ARCHIVE_CACHE
        routes_library._archive_cache_get((1, "/fixture", "video", True))
        routes_library._archive_cache_put((70, "/fixture", "video", True), {"pending_as_of": 70})
        assert (2, "/fixture", "video", True) not in routes_library._ARCHIVE_CACHE
    finally:
        routes_library._ARCHIVE_CACHE.clear()
        routes_library._ARCHIVE_INFLIGHT.clear()


def test_archive_pending_timeout_clears_own_inflight(monkeypatch, tmp_path):
    from concurrent.futures import Future

    routes_library._ARCHIVE_CACHE.clear()
    routes_library._ARCHIVE_INFLIGHT.clear()
    row = SimpleNamespace(id=91, path=str(tmp_path), include_mode="video", recursive=True)
    pending: Future = Future()
    monkeypatch.setattr(routes_library._ARCHIVE_EXECUTOR, "submit", lambda *a, **k: pending)
    try:
        result = asyncio.run(
            routes_library._archive_pending(
                row,
                "fail",
                deadline=time.monotonic() + 0.05,
                max_entries=10,
            )
        )
        assert result["pending_reason"] == "time-budget"
        assert not routes_library._ARCHIVE_INFLIGHT
    finally:
        routes_library._ARCHIVE_CACHE.clear()
        routes_library._ARCHIVE_INFLIGHT.clear()


def test_archive_pending_queue_limit_does_not_add_inflight(tmp_path):
    routes_library._ARCHIVE_CACHE.clear()
    routes_library._ARCHIVE_INFLIGHT.clear()
    row = SimpleNamespace(id=92, path=str(tmp_path), include_mode="video", recursive=True)
    try:
        for i in range(routes_library.ARCHIVE_PENDING_MAX_INFLIGHT):
            routes_library._ARCHIVE_INFLIGHT[(i, "/busy", "video", True)] = object()
        result = asyncio.run(
            routes_library._archive_pending(
                row,
                "fail",
                deadline=time.monotonic() + 1,
                max_entries=10,
            )
        )
        assert result["pending_reason"] == "queue-limit"
        assert (row.id, str(tmp_path), "video", True) not in routes_library._ARCHIVE_INFLIGHT
    finally:
        routes_library._ARCHIVE_CACHE.clear()
        routes_library._ARCHIVE_INFLIGHT.clear()


async def test_claim_part_rejects_unrelated_caption_and_size(client):
    library_id = _seed(client)
    version = "ver-1"
    token = "b" * 64

    async def setup():
        async with client.app.state.db.write() as session:
            row = LibraryFile(
                library_id=library_id,
                rel_path="Movies/a.mp4",
                name="a.mp4",
                ext=".mp4",
                media_kind="video",
                size=10,
                mtime_ns=123,
                sha256=token,
                status=LIB_FILE_UPLOADING,
                part_count=2,
            )
            session.add(row)
            await session.flush()
            part = LibraryPart(
                file_id=row.id,
                idx=0,
                offset=0,
                length=5,
                status=LIB_PART_UPLOADING,
                send_random_id=7,
                send_state="unknown",
            )
            session.add(part)
            await session.flush()
            return row.id, part.id

    file_id, part_id = client.portal.call(setup)

    class FakeClient:
        def __init__(self, messages):
            self.messages = messages

        async def get_messages(self, peer, **kwargs):
            return self.messages

    async def run(messages):
        worker = jobs.LibraryWorker(
            settings=client.app.state.settings,
            db=client.app.state.db,
            runtimes=None,
            streamer=None,
            cache=None,
        )
        async with client.app.state.db.read() as session:
            row = await session.get(LibraryFile, file_id)
            part = await session.get(LibraryPart, part_id)
        runtime = SimpleNamespace(client=FakeClient(messages))
        return await worker._claim_part(
            runtime,
            "peer",
            part,
            token,
            2,
            1,
            file_row=row,
            file_size=10,
            version=version,
        )

    unrelated = SimpleNamespace(
        id=99,
        document=SimpleNamespace(size=1),
        caption="unrelated",
        peer_id=SimpleNamespace(channel_id=1),
    )
    assert not client.portal.call(run, [unrelated])
    exact = SimpleNamespace(
        id=100,
        document=SimpleNamespace(id=1001, size=5),
        caption=uploader.part_caption("Movies/a.mp4", 0, 2, 5, token, version),
        peer_id=SimpleNamespace(channel_id=1),
    )
    assert client.portal.call(run, [exact])
    async with client.app.state.db.read() as session:
        part = await session.get(LibraryPart, part_id)
    assert part.message_id == 100 and part.status == LIB_PART_SENT
    assert part.document_id == 1001 and part.document_size == 5


async def test_claim_part_refuses_ambiguous_matches(client):
    library_id = _seed(client)
    token = "c" * 64
    version = "ver-2"

    async def setup():
        async with client.app.state.db.write() as session:
            row = LibraryFile(
                library_id=library_id,
                rel_path="Movies/a.mp4",
                name="a.mp4",
                size=5,
                mtime_ns=1,
                sha256=token,
                status=LIB_FILE_UPLOADING,
                part_count=1,
            )
            session.add(row)
            await session.flush()
            part = LibraryPart(
                file_id=row.id,
                idx=0,
                offset=0,
                length=5,
                status=LIB_PART_UPLOADING,
                send_random_id=8,
            )
            session.add(part)
            await session.flush()
            return row.id, part.id

    file_id, part_id = client.portal.call(setup)

    class FakeClient:
        async def get_messages(self, peer, **kwargs):
            return [exact(101), exact(102)]

    def exact(mid):
        return SimpleNamespace(
            id=mid,
            document=SimpleNamespace(id=1000 + mid, size=5),
            caption=uploader.part_caption("Movies/a.mp4", 0, 1, 5, token, version),
            peer_id=SimpleNamespace(channel_id=1),
        )

    async def run():
        worker = jobs.LibraryWorker(
            settings=client.app.state.settings,
            db=client.app.state.db,
            runtimes=None,
            streamer=None,
            cache=None,
        )
        async with client.app.state.db.read() as session:
            row = await session.get(LibraryFile, file_id)
            part = await session.get(LibraryPart, part_id)
        return await worker._claim_part(
            SimpleNamespace(client=FakeClient()),
            "peer",
            part,
            token,
            1,
            1,
            file_row=row,
            file_size=5,
            version=version,
        )

    assert not client.portal.call(run)
    async with client.app.state.db.read() as session:
        part = await session.get(LibraryPart, part_id)
    assert part.message_id is None


async def test_prepare_part_send_persists_random_id_and_reuses_it(client):
    library_id = _seed(client)

    async def setup():
        async with client.app.state.db.write() as session:
            row = LibraryFile(
                library_id=library_id,
                rel_path="Movies/a.mp4",
                name="a.mp4",
                size=10,
                mtime_ns=1,
                status=LIB_FILE_UPLOADING,
                part_count=1,
            )
            session.add(row)
            await session.flush()
            part = LibraryPart(file_id=row.id, idx=0, offset=0, length=10)
            session.add(part)
            await session.flush()
            return row.id, part.id

    file_id, part_id = client.portal.call(setup)

    async def run():
        worker = jobs.LibraryWorker(
            settings=client.app.state.settings,
            db=client.app.state.db,
            runtimes=None,
            streamer=None,
            cache=None,
        )
        first = await worker._prepare_part_send(
            part_id,
            file_id=file_id,
            idx=0,
            count=1,
            offset=0,
            length=10,
            version="v1",
            channel_id=0,
        )
        await worker._mark_part_sending(part_id)
        await worker._mark_part_unknown(part_id)
        second = await worker._prepare_part_send(
            part_id,
            file_id=file_id,
            idx=0,
            count=1,
            offset=0,
            length=10,
            version="v1",
            channel_id=0,
        )
        return first, second

    first, second = client.portal.call(run)
    assert first == second
    assert first != 0


async def test_file_detail_reports_storage_health_without_secrets(client, admin):
    library_id = _seed(client)

    async def setup():
        async with client.app.state.db.write() as session:
            row = LibraryFile(
                library_id=library_id,
                rel_path="Movies/a.mp4",
                name="a.mp4",
                size=10,
                sha256="d" * 64,
                status=LIB_FILE_DONE,
                part_count=2,
                verify_mode="sample",
                verified_at=jobs.now(),
                error="secret /host/path failure",
            )
            session.add(row)
            await session.flush()
            parts = [
                LibraryPart(
                    file_id=row.id,
                    idx=0,
                    offset=0,
                    length=5,
                    message_id=10,
                    status=LIB_PART_VERIFIED,
                ),
                LibraryPart(
                    file_id=row.id,
                    idx=1,
                    offset=5,
                    length=5,
                    message_id=11,
                    status=LIB_PART_VERIFIED,
                ),
            ]
            session.add_all(parts)
            await session.flush()
            version = uploader.file_version(10, int(row.mtime_ns or 0))
            digest = verification.layout_hash(row.id, version, 1, 777001, parts)
            session.add(
                LibraryFileCheck(
                    file_id=row.id,
                    library_id=library_id,
                    account_id=1,
                    channel_id=777001,
                    file_version=version,
                    layout_hash=digest,
                    mode="sample",
                    result=LIB_CHECK_OK,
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
    data = response.json()
    assert data["verify_mode"] == "sample"
    assert data["storage"]["parts_stored"] == 2
    assert data["storage"]["parts_verified"] == 2
    assert data["storage"]["coverage"] == "complete"
    assert data["storage"]["message_count"] == 2
    assert data["storage"]["remote_state"] == "verified"
    assert data["storage"]["content_state"] == "sample_match"
    assert data["storage"]["latest_check"]["mode"] == "sample"
    assert data["storage"]["latest_check"]["result"] == "ok"
    assert "sha256" not in data
    assert "error" not in data
    assert "secret" not in response.text


async def test_process_file_reuses_random_id_after_lost_send_and_records_mode(client, tmp_path):
    library_id = _seed(client)
    root = tmp_path / "lib"
    root.mkdir()
    path = root / "Movies"
    path.mkdir()
    (path / "a.mp4").write_bytes(b"0123456789")

    async def setup():
        async with client.app.state.db.write() as session:
            job = LibraryJob(
                library_id=library_id,
                kind="upload",
                root=str(root),
                options_json={"verify_mode": "size"},
                status="done",
            )
            session.add(job)
            await session.flush()
            row = LibraryFile(
                library_id=library_id,
                job_id=job.id,
                rel_path="Movies/a.mp4",
                name="a.mp4",
                ext=".mp4",
                media_kind="video",
                size=10,
                mtime_ns=(root / "Movies/a.mp4").stat().st_mtime_ns,
                status="pending",
            )
            session.add(row)
            await session.flush()
            return job.id, row.id, row.library_id

    job_id, file_id, lib_id = client.portal.call(setup)

    class Sender:
        def __init__(self):
            self.random_ids = []

        async def upload_library_range(self, *args, **kwargs):
            return SimpleNamespace(parts=1)

        async def send_library_document(self, *args, **kwargs):
            self.random_ids.append(int(kwargs["random_id"]))
            if len(self.random_ids) == 1:
                raise TimeoutError("response lost")
            return SimpleNamespace(id=555, document=SimpleNamespace(id=555, size=10))

    sender = Sender()

    class Client:
        async def get_messages(self, peer, **kwargs):
            return []

    runtime = SimpleNamespace(
        account_id=1,
        client=Client(),
        sender=sender,
        note_flood=lambda seconds: asyncio.sleep(0),
    )
    class Messages:
        async def get(self, runtime, library, message_id, **kwargs):
            return SimpleNamespace(
                id=message_id,
                document=SimpleNamespace(id=555, size=10, access_hash=1, dc_id=2),
                chat_id=-1000000000777001,
                peer_id=SimpleNamespace(channel_id=777001),
            )

    worker = jobs.LibraryWorker(
        settings=client.app.state.settings,
        db=client.app.state.db,
        runtimes=SimpleNamespace(get=lambda account_id: runtime),
        streamer=SimpleNamespace(messages=Messages()),
        cache=None,
    )
    # Keep the test deterministic: no video probe and one small part.
    client.app.state.settings.library_hash_max_bytes = 0
    # Run on the application's loop: the TestClient lifespan already owns the
    # async database write lock on that loop, and this upload retries after a
    # two-second backoff while the background worker can be waking up.
    result = client.portal.call(lambda: worker._process_file(file_id, job_id, lib_id, root))
    assert result == {"status": "done", "bytes": 10}
    assert len(sender.random_ids) == 2
    assert sender.random_ids[0] == sender.random_ids[1]
    async with client.app.state.db.read() as session:
        row = await session.get(LibraryFile, file_id)
        part = (await session.execute(select(LibraryPart).where(LibraryPart.file_id == file_id))).scalars().one()
        version = (
            await session.execute(
                select(LibraryFileVersion).where(LibraryFileVersion.file_id == file_id)
            )
        ).scalars().one()
        check = (
            await session.execute(
                select(LibraryFileCheck)
                .where(LibraryFileCheck.file_id == file_id)
                .order_by(LibraryFileCheck.id.desc())
            )
        ).scalars().first()
    # 055: verification happens before publication.  The manifest transaction
    # is what switches the current pointer and marks the file DONE.
    assert row.status == LIB_FILE_UPLOADING
    assert row.version_uuid == ""
    assert version.state == "verified"
    assert version.hash_provenance == row.hash_provenance
    assert check is not None and check.mode == "size" and check.result == "ok"
    assert check.version_uuid == version.version_uuid
    assert part.message_id == 555
    assert part.document_id == 555 and part.document_size == 10
    assert part.remote_account_id == 1
    assert part.send_state == "sent"
    assert part.send_random_id == sender.random_ids[0]


async def test_verify_job_records_evidence_without_touching_upload_state(client, tmp_path):
    library_id = _seed(client)
    root = tmp_path / "lib"
    root.mkdir()
    _set_library_root(client, library_id, root)
    (root / "Movies").mkdir()
    (root / "Movies" / "missing-size.mkv").write_bytes(b"x" * 10)

    async def setup(mode: str):
        rel_path = f"Movies/missing-{mode}.mkv"
        async with client.app.state.db.write() as session:
            job = LibraryJob(
                library_id=library_id,
                kind="verify",
                root=str(root),
                options_json={"verify_mode": mode},
                paths_json=[rel_path],
                status="queued",
            )
            session.add(job)
            await session.flush()
            row = LibraryFile(
                library_id=library_id,
                job_id=job.id,
                rel_path=rel_path,
                name=Path(rel_path).name,
                size=10,
                part_count=1,
                parts_json=[{"idx": 0, "offset": 0, "length": 10, "message_id": 10, "channel_id": 777001}],
                status=LIB_FILE_DONE,
            )
            session.add(row)
            await session.flush()
            session.add(
                LibraryPart(
                    file_id=row.id,
                    idx=0,
                    offset=0,
                    length=10,
                    message_id=10,
                    channel_id=777001,
                    status=LIB_PART_VERIFIED,
                )
            )
            await session.flush()
            return job.id, row.id

    class Messages:
        async def get(self, runtime, library, message_id, **kwargs):
            return SimpleNamespace(
                id=message_id,
                chat_id=-1000000000777001,
                peer_id=SimpleNamespace(channel_id=777001),
                document=SimpleNamespace(id=99, size=10, access_hash=1, dc_id=2),
            )

    runtime = SimpleNamespace(account_id=1, client=SimpleNamespace())
    worker = jobs.LibraryWorker(
        settings=client.app.state.settings,
        db=client.app.state.db,
        runtimes=SimpleNamespace(get=lambda account_id: runtime),
        streamer=SimpleNamespace(messages=Messages()),
        cache=None,
    )

    async def run(mode: str, *, delete_source: bool = False):
        job_id, file_id = await setup(mode)
        if mode == "sample" and not delete_source:
            # sample needs a source; path does not exist for missing-sample.mkv
            pass
        async with client.app.state.db.read() as session:
            job = await session.get(LibraryJob, job_id)
            library = await session.get(Library, library_id)
            before = await session.get(LibraryFile, file_id)
            before_verified = before.verified_at
            before_status = before.status
        await worker._verify_job(job, library, root)
        async with client.app.state.db.read() as session:
            row = await session.get(LibraryFile, file_id)
            checks = list(
                (await session.execute(select(LibraryFileCheck).where(LibraryFileCheck.file_id == file_id))).scalars().all()
            )
            part = (
                await session.execute(select(LibraryPart).where(LibraryPart.file_id == file_id))
            ).scalars().one()
            return (
                row.status,
                row.verified_at,
                checks,
                part.status,
                before_status,
                before_verified,
            )

    status, verified_at, checks, part_status, before_status, before_verified = client.portal.call(
        lambda: run("sample")
    )
    # A missing source is a failed check, not a failed upload and not a DONE file.
    assert status == before_status
    assert verified_at == before_verified
    assert part_status == LIB_PART_VERIFIED
    assert len(checks) == 1
    assert checks[0].result == LIB_CHECK_FAILED
    assert checks[0].error_category == "local_source"
    assert checks[0].mode == "sample"

    status, verified_at, checks, part_status, before_status, before_verified = client.portal.call(
        lambda: run("size")
    )
    assert status == before_status
    assert verified_at == before_verified
    assert part_status == LIB_PART_VERIFIED
    assert checks[0].result == LIB_CHECK_OK
    assert checks[0].mode == "size"
    assert checks[0].bytes_checked == 0


async def test_verify_job_honours_floodwait_without_touching_upload_state(client, tmp_path):
    from telethon import errors as tg_errors

    library_id = _seed(client)
    root = tmp_path / "lib"
    root.mkdir()
    (root / "Movies").mkdir()
    (root / "Movies" / "a.mkv").write_bytes(b"x" * 10)

    async def setup():
        async with client.app.state.db.write() as session:
            job = LibraryJob(
                library_id=library_id,
                kind="verify",
                root=str(root),
                options_json={"verify_mode": "size"},
                paths_json=["Movies/a.mkv"],
                status="queued",
            )
            session.add(job)
            await session.flush()
            row = LibraryFile(
                library_id=library_id,
                job_id=job.id,
                rel_path="Movies/a.mkv",
                name="a.mkv",
                size=10,
                part_count=1,
                parts_json=[
                    {"idx": 0, "offset": 0, "length": 10, "message_id": 10, "channel_id": 777001}
                ],
                status=LIB_FILE_DONE,
            )
            session.add(row)
            await session.flush()
            session.add(
                LibraryPart(
                    file_id=row.id,
                    idx=0,
                    offset=0,
                    length=10,
                    message_id=10,
                    channel_id=777001,
                    status=LIB_PART_VERIFIED,
                )
            )
            await session.flush()
            return job.id, row.id

    job_id, file_id = client.portal.call(setup)
    waits: list[int] = []

    class Messages:
        async def get(self, runtime, library, message_id, **kwargs):
            raise tg_errors.FloodWaitError(request=None, capture=42)

    async def note_flood(seconds: int):
        waits.append(int(seconds))

    runtime = SimpleNamespace(account_id=1, client=SimpleNamespace(), note_flood=note_flood)
    worker = jobs.LibraryWorker(
        settings=client.app.state.settings,
        db=client.app.state.db,
        runtimes=SimpleNamespace(get=lambda account_id: runtime),
        streamer=SimpleNamespace(messages=Messages()),
        cache=None,
    )

    async def run():
        async with client.app.state.db.read() as session:
            job = await session.get(LibraryJob, job_id)
            library = await session.get(Library, library_id)
            row = await session.get(LibraryFile, file_id)
            before_status = row.status
            before_attempts = row.attempts
        with pytest.raises(jobs.RetryLater) as caught:
            await worker._verify_job(job, library, root)
        async with client.app.state.db.read() as session:
            row = await session.get(LibraryFile, file_id)
            checks = list(
                (
                    await session.execute(
                        select(LibraryFileCheck).where(LibraryFileCheck.file_id == file_id)
                    )
                ).scalars().all()
            )
        return caught.value.delay, before_status, before_attempts, row.status, row.attempts, checks

    delay, before_status, before_attempts, status, attempts, checks = client.portal.call(run)
    assert delay == 43
    assert waits == [42]
    assert status == before_status
    assert attempts == before_attempts
    assert len(checks) == 1
    assert checks[0].result == LIB_CHECK_FAILED
    assert checks[0].error_category == "rate_limit"


async def test_verify_entry_defaults_to_metadata_and_requires_source_for_content(
    client, admin, tmp_path
):
    library_id = _seed(client)

    async def setup():
        async with client.app.state.db.write() as session:
            row = LibraryFile(
                library_id=library_id,
                rel_path="Movies/a.mp4",
                name="a.mp4",
                size=10,
                status=LIB_FILE_DONE,
            )
            session.add(row)
            await session.flush()
            return row.id

    file_id = client.portal.call(setup)
    response = client.post(
        f"/api/library/entries/{file_id}/verify?library_id={library_id}",
        headers={"x-csrf-token": admin},
    )
    assert response.status_code == 200, response.text

    async def job_options():
        async with client.app.state.db.read() as session:
            job = await session.get(LibraryJob, response.json()["id"])
            return job.options_json

    options = client.portal.call(job_options)
    assert options["verify_mode"] == "size"
    assert options["file_id"]
    assert "file_version" in options
    assert "layout_hash" in options

    response = client.post(
        f"/api/library/entries/{file_id}/verify?library_id={library_id}&verify_mode=full",
        headers={"x-csrf-token": admin},
    )
    assert response.status_code == 409
    assert "本地源不可用" in response.json()["detail"]


async def test_verify_entry_uses_library_root_for_a_watch_source(client, admin, tmp_path):
    library_id = _seed(client)
    client.app.state.settings.library_import_roots = str(tmp_path)
    _set_library_root(client, library_id, tmp_path)
    inbox = tmp_path.parent / f"{tmp_path.name}-inbox"
    inbox.mkdir(exist_ok=True)
    (inbox / "a.mkv").write_bytes(b"x" * 10)

    async def setup():
        async with client.app.state.db.write() as session:
            source = LibraryWatchSource(library_id=library_id, path=str(inbox))
            session.add(source)
            await session.flush()
            row = LibraryFile(
                library_id=library_id,
                rel_path="Movies/a.mkv",
                name="a.mkv",
                size=10,
                status=LIB_FILE_DONE,
                watch_source_id=source.id,
                source_path=str(inbox / "a.mkv"),
            )
            session.add(row)
            await session.flush()
            return row.id

    file_id = client.portal.call(setup)
    response = client.post(
        f"/api/library/entries/{file_id}/verify?library_id={library_id}",
        headers={"x-csrf-token": admin},
    )
    assert response.status_code == 200, response.text

    async def inspect_job():
        async with client.app.state.db.read() as session:
            job = await session.get(LibraryJob, response.json()["id"])
            check = (
                await session.execute(
                    select(LibraryFileCheck).where(LibraryFileCheck.job_id == job.id)
                )
            ).scalars().first()
            return job.root, check

    root, check = client.portal.call(inspect_job)
    assert root == str(tmp_path)
    assert check.result == LIB_CHECK_QUEUED
    check_id = int(check.id)

    async def fail_job():
        worker = jobs.LibraryWorker(
            settings=client.app.state.settings,
            db=client.app.state.db,
            runtimes=SimpleNamespace(get=lambda account_id: None),
            streamer=SimpleNamespace(),
            cache=None,
        )
        await worker._fail_job(response.json()["id"], RuntimeError("job root is not configured"))
        async with client.app.state.db.read() as session:
            job = await session.get(LibraryJob, response.json()["id"])
            fresh_check = await session.get(LibraryFileCheck, check_id)
            return job.status, fresh_check.result

    status, result = client.portal.call(fail_job)
    assert status == LIB_JOB_FAILED
    assert result == LIB_CHECK_FAILED


async def test_verify_error_categories_are_safe_and_stable():
    assert jobs._verify_error_category(RuntimeError("local source unavailable")) == "local_source"
    assert jobs._verify_error_category(RuntimeError("source file changed during verification")) == "source_changed"
    assert jobs._verify_error_category(RuntimeError("part 0 metadata timed out")) == "timeout"
    assert jobs._verify_error_category(RuntimeError("part 0 hash mismatch")) == "integrity"
    text = jobs._safe_verify_error(RuntimeError("secret /host/path"))
    assert text.startswith("verify:unknown:")
    assert "secret" not in text and "/host" not in text


def test_entry_source_snapshot_marks_same_size_new_inode_as_changed(client, admin, tmp_path):
    library_id = _seed(client)
    _set_library_root(client, library_id, tmp_path)
    path = tmp_path / "a.bin"
    path.write_bytes(b"x" * 10)
    stat = path.stat()

    async def seed_row():
        async with client.app.state.db.write() as session:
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
                rel_path="a.bin",
                name="a.bin",
                size=10,
                mtime_ns=int(stat.st_mtime_ns),
                source_ino=int(stat.st_ino),
                source_dev=int(stat.st_dev),
                status=LIB_FILE_DONE,
                part_count=1,
                parts_json=[{"idx": 0, "offset": 0, "length": 10, "message_id": 1}],
            )
            session.add(row)
            await session.flush()
            return row.id

    file_id = client.portal.call(seed_row)
    body = client.get(f"/api/library/entries/{file_id}?library_id={library_id}").json()
    assert body["storage"]["source_available"] is True
    assert body["storage"]["source_changed"] is False

    replacement = tmp_path / "replacement.bin"
    replacement.write_bytes(b"y" * 10)
    os.utime(replacement, ns=(stat.st_atime_ns, stat.st_mtime_ns))
    os.replace(replacement, path)
    body = client.get(f"/api/library/entries/{file_id}?library_id={library_id}").json()
    assert body["storage"]["source_available"] is False
    assert body["storage"]["source_changed"] is True
    assert body["storage"]["available_verify_modes"] == ["size"]


async def test_import_check_parts_rejects_identity_mismatches():
    def message(message_id, *, doc_id=55, size=5, channel=777001, dc=2):
        return SimpleNamespace(
            id=message_id,
            chat_id=channel,
            caption="",
            document=SimpleNamespace(id=doc_id, size=size, dc_id=dc),
        )

    library = SimpleNamespace(channel_id=777001, account_id=1)
    part = importer.ImportPart(
        0,
        0,
        5,
        100,
        channel_id=777001,
        document_id=55,
        document_dc_id=2,
        document_size=5,
        remote_account_id=1,
    )
    file = importer.ImportFile("a.mp4", 5, "", "", (part,))

    class FakeClient:
        def __init__(self, messages):
            self.messages = messages

        async def get_messages(self, peer, ids):
            return self.messages

    good = await jobs.LibraryWorker._check_import_parts(
        None, FakeClient([message(100)]), None, file, library
    )
    assert good == ""

    wrong_channel = await jobs.LibraryWorker._check_import_parts(
        None, FakeClient([message(100, channel=777002)]), None, file, library
    )
    assert "belongs to another channel" in wrong_channel

    wrong_document = await jobs.LibraryWorker._check_import_parts(
        None, FakeClient([message(100, doc_id=56)]), None, file, library
    )
    assert "document identity mismatch" in wrong_document

    wrong_account = importer.ImportFile(
        "a.mp4",
        5,
        "",
        "",
        (
            importer.ImportPart(
                0,
                0,
                5,
                100,
                channel_id=777001,
                document_id=55,
                document_dc_id=2,
                document_size=5,
                remote_account_id=2,
            ),
        ),
    )
    wrong_account_error = await jobs.LibraryWorker._check_import_parts(
        None, FakeClient([message(100)]), None, wrong_account, library
    )
    assert "belongs to another account" in wrong_account_error


def test_manifest_rejects_duplicate_remote_messages():
    parts = (
        importer.ImportPart(0, 0, 5, 100, channel_id=777001),
        importer.ImportPart(1, 5, 5, 100, channel_id=777001),
    )
    with pytest.raises(importer.ImportError, match="same remote message"):
        importer._normalise_parts(parts, 10)
