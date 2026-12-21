#!/usr/bin/env python3
"""Serve tg-copy with a disposable SQLite fixture for browser integration tests.

This is a CI/test-only server. It uses a temporary data directory, a synthetic
local admin, and synthetic library rows. It never reads the project .env, the
production database, Telegram sessions, or host media.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "backend"))


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=8001)
    parser.add_argument("--data-dir", default=".tmp/e2e-data")
    parser.add_argument("--static-dir", default="frontend/dist")
    args = parser.parse_args()

    data_dir = (ROOT / args.data_dir).resolve()
    static_dir = (ROOT / args.static_dir).resolve()
    if data_dir.exists():
        shutil.rmtree(data_dir)
    data_dir.mkdir(parents=True)
    fixture_root = data_dir / "library"
    watch_root = data_dir / "watch"
    fixture_root.mkdir()
    second_root = fixture_root / "second"
    second_root.mkdir()
    watch_root.mkdir()
    fail_dir = watch_root / "fail"
    fail_dir.mkdir()
    (fail_dir / "PENDING-FIXTURE.mp4").write_bytes(b"x" * 10)

    import asyncio

    # app.main creates a module-level app at import time; keep that import free of
    # the project .env and production credentials even on a bare CI runner.
    os.environ.setdefault("TELEGRAM_API_ID", "1000001")
    os.environ.setdefault("TELEGRAM_API_HASH", "0123456789abcdef0123456789abcdef")
    os.environ.setdefault("SECRET_KEY", "e2e-only-secret-not-for-production")
    os.environ.setdefault("DATA_DIR", str(data_dir))
    os.environ.setdefault("LIBRARY_LIFECYCLE_SNAPSHOT", str(data_dir / "runtime" / "lifecycle.json"))

    import uvicorn
    from app.config import Settings
    from app.db.models import (
        LIB_FILE_DONE,
        LIB_PART_VERIFIED,
        Account,
        AdminUser,
        Delivery,
        Destination,
        Library,
        LibraryFile,
        LibraryFileVersion,
        LibraryJob,
        LibraryManifestGeneration,
        LibraryPart,
        LibraryWatchSource,
        Route,
        Source,
    )
    from app.db.session import Database
    from app.main import create_app
    from app.security.auth import AuthService
    from app.utils import now, utc_iso

    settings = Settings(
        _env_file=None,
        data_dir=data_dir,
        static_dir=static_dir,
        database_url=f"sqlite+aiosqlite:///{(data_dir / 'tgcopy.db').as_posix()}",
        secret_key="e2e-only-secret-not-for-production",
        telegram_api_id=1000001,
        telegram_api_hash="0123456789abcdef0123456789abcdef",
        library_import_roots=str(fixture_root),
        library_watch_roots=str(watch_root),
        admin_username="admin",
        cookie_secure=False,
    )

    async def seed() -> None:
        db = Database(settings.db_url)
        await db.migrate()
        auth = AuthService(settings.secret_key or "")
        stamp = now()
        async with db.write() as session:
            admin = AdminUser(username="admin", password_hash=auth.hash_password("e2e-password"))
            account = Account(phone="+10000000001", username="synthetic", first_name="Synthetic", status="offline", paused=True)
            session.add_all([admin, account])
            await session.flush()
            library = Library(
                name="测试媒体库",
                account_id=account.id,
                channel_id=9001,
                channel_access_hash=1,
                channel_title="测试频道",
                root=str(fixture_root),
                enabled=True,
                dav_enabled=False,
            )
            session.add(library)
            await session.flush()
            second_library = Library(
                name="深链测试库",
                account_id=account.id,
                channel_id=9002,
                channel_access_hash=2,
                channel_title="深链测试频道",
                root=str(second_root),
                enabled=True,
                dav_enabled=False,
            )
            session.add(second_library)
            await session.flush()
            source = LibraryWatchSource(
                library_id=library.id,
                path=str(watch_root),
                label="fixture",
                delete_after_upload=True,
                enabled=False,
            )
            session.add(source)
            await session.flush()
            fail_source = LibraryWatchSource(
                id=4,
                library_id=library.id,
                path=str(fail_dir),
                label="Scraper Fail",
                target_prefix="Fail",
                include_mode="video",
                recursive=True,
                delete_after_upload=True,
                completion_mode="atomic",
                enabled=True,
            )
            session.add(fail_source)
            await session.flush()
            # PRODUCT-005 real-backend fixture: one failed delivery whose rule
            # exists, so the delivery drawer -> rule -> back path is exercised
            # against real API/SQLite rather than only the mock server.
            tg_source = Source(
                account_id=account.id,
                channel_id=9101,
                title="Synthetic source",
                enabled=True,
            )
            destination = Destination(
                account_id=account.id,
                channel_id=9201,
                title="Synthetic destination",
                can_post=True,
            )
            session.add_all([tg_source, destination])
            await session.flush()
            route = Route(
                id=7,
                account_id=account.id,
                source_id=tg_source.id,
                destination_id=destination.id,
                mode="forward",
                enabled=True,
            )
            session.add(route)
            await session.flush()
            session.add(
                Delivery(
                    id=1,
                    route_id=route.id,
                    source_id=tg_source.id,
                    src_channel_id=tg_source.channel_id,
                    src_msg_id=1001,
                    strategy="forward",
                    status="failed",
                    origin="live",
                    attempts=2,
                    next_attempt_at=stamp,
                    dst_channel_id=destination.channel_id,
                    preview="Synthetic failed delivery SYNTH",
                    error="synthetic delivery failure",
                    received_at=stamp,
                )
            )
            statuses = ("done", "failed", "cancelled")
            kinds = ("upload", "verify", "cleanup", "import")
            for job_id in range(1, 138):
                file_count = 25 if job_id == 42 else 1
                status = "done" if job_id == 42 else statuses[job_id % len(statuses)]
                kind = "upload" if job_id == 42 else kinds[job_id % len(kinds)]
                options = {"ephemeral": True, "source": "fixture", "source_id": 3}
                if job_id == 42:
                    options = {
                        "ephemeral": True,
                        "source_id": 4,
                        "watch_source_id": 4,
                        "source_snapshot": {"id": 4, "role": "fail"},
                        "origin": {
                            "kind": "qb-handoff",
                            "torrent_hash": "a1b2c3d4e5f6" * 3 + "a1b2",
                            "torrent_hash_short": "a1b2c3d4e5f6",
                            "torrent_name": "SYNTH-042.mkv",
                            "torrent_size": 1048576,
                            "added_on": 1700000000,
                            "completed_at": 1700003600,
                            "handoff_at": 1700003600,
                            "amane_task_id": 52035,
                            "amane_source_task_id": 52033,
                            "amane_library_id": 1,
                            "amane_task_finished_at": 1700003700,
                            "covered_files": 24,
                            "total_files": 24,
                        },
                        "cleanup_policy": {
                            "delete_after_upload": True,
                            "completion_mode": "atomic",
                            "watch_source_id": 4,
                            "captured_at": int(stamp.timestamp()),
                        },
                    }
                job = LibraryJob(
                    id=job_id,
                    library_id=library.id,
                    kind=kind,
                    root=str(fixture_root),
                    paths_json=[],
                    options_json=options,
                    status=status,
                    total=file_count,
                    done=file_count if status == "done" else 0,
                    manifest_state="sent" if status == "done" else "none",
                    manifest_message_id=900000 + job_id,
                    finished_at=stamp,
                    created_at=stamp,
                    updated_at=stamp,
                )
                session.add(job)
                await session.flush()
                for index in range(file_count):
                    message_id = 900000 + job_id * 1000 + index
                    versioned = job_id == 42 and index == 24
                    batch_target = job_id == 42 and index == 21
                    batch_target_two = job_id == 42 and index == 20
                    versioned_any = versioned or batch_target or batch_target_two
                    version_uuid = (
                        "11111111-2222-4333-8444-555555555555"
                        if versioned
                        else "44444444-2222-4333-8444-555555555555"
                        if batch_target
                        else "66666666-2222-4333-8444-555555555555"
                        if batch_target_two
                        else ""
                    )
                    row = LibraryFile(
                        library_id=library.id,
                        job_id=job_id,
                        rel_path=(
                            f"Shows/TASK-{job_id}/{'versioned.mkv' if versioned else 'batch-target.mkv' if batch_target else 'batch-target-two.mkv'}"
                            if versioned_any
                            else f"Shows/TASK-{job_id}/video-{index}.mkv"
                        ),
                        name=(
                            "versioned.mkv"
                            if versioned
                            else "batch-target.mkv"
                            if batch_target
                            else "batch-target-two.mkv"
                            if batch_target_two
                            else f"video-{index}.mkv"
                        ),
                        ext=".mkv",
                        media_kind="video",
                        size=1048576,
                        status=LIB_FILE_DONE,
                        part_count=1,
                        message_ids=[message_id],
                        parts_json=[
                            {
                                "idx": 0,
                                "offset": 0,
                                "length": 1048576,
                                "message_id": message_id,
                                "channel_id": 9001,
                                "status": LIB_PART_VERIFIED,
                            }
                        ],
                        verify_mode="sample",
                        verified_at=stamp,
                        uploaded_at=stamp,
                        version_uuid=version_uuid,
                        sha256=("a" * 64) if versioned_any else "",
                        hash_provenance="original_local_bound" if versioned_any else "legacy_unknown",
                        cleanup_state="retained" if versioned_any else "cleaned",
                        cleanup_reason="candidate version failed; old version remains readable"
                        if versioned_any
                        else "",
                        cleanup_checked_at=stamp if versioned_any else None,
                        watch_source_id=None if versioned_any else (4 if job_id == 42 else source.id),
                        source_path=str(
                            (fail_dir if job_id == 42 else watch_root)
                            / (
                                "versioned.mkv"
                                if versioned
                                else "batch-target.mkv"
                                if batch_target
                                else "batch-target-two.mkv"
                                if batch_target_two
                                else f"job-{job_id}-{index}.mkv"
                            )
                        ),
                        source_deleted_at=None if versioned_any else stamp,
                    )
                    session.add(row)
                    await session.flush()
                    if versioned_any:
                        versions = (
                            (
                                ("current", version_uuid, 1048576, message_id, 900001),
                                ("failed", "22222222-3333-4444-8555-666666666666", 2097152, message_id + 1, 900002),
                                ("verified", "33333333-4444-4555-8666-777777777777", 1048576, message_id + 2, 900003),
                            )
                            if versioned
                            else (
                                ("current", version_uuid, 1048576, message_id, 900011),
                                ("failed", "55555555-3333-4444-8555-666666666666", 1572864, message_id + 50, 900012),
                                ("verified", "88888888-2222-4333-8444-555555555555", 1048576, message_id + 51, 900013),
                            )
                            if batch_target
                            else (
                                ("current", version_uuid, 1048576, message_id, 900021),
                                ("verified", "77777777-2222-4333-8444-555555555555", 1048576, message_id + 50, 900022),
                            )
                        )
                        for state, version, length, msg_id, doc_id in versions:
                            session.add(
                                LibraryFileVersion(
                                    file_id=row.id,
                                    version_uuid=version,
                                    job_id=job_id,
                                    size=length,
                                    sha256=("a" if state == "current" else "b" if state == "failed" else "c") * 64,
                                    hash_provenance="original_local_bound",
                                    parts_json=[
                                        {
                                            "idx": 0,
                                            "offset": 0,
                                            "length": length,
                                            "message_id": msg_id,
                                            "channel_id": 9001,
                                            "remote_account_id": account.id,
                                            "document_id": doc_id,
                                            "document_size": length,
                                            "status": LIB_PART_VERIFIED,
                                        }
                                    ],
                                    state=state,
                                )
                            )
                            session.add(
                                LibraryPart(
                                    file_id=row.id,
                                    version_uuid=version,
                                    idx=0,
                                    offset=0,
                                    length=length,
                                    message_id=msg_id,
                                    channel_id=9001,
                                    document_id=doc_id,
                                    document_size=length,
                                    remote_account_id=account.id,
                                    status=LIB_PART_VERIFIED,
                                )
                            )
                    else:
                        session.add(
                            LibraryPart(
                                file_id=row.id,
                                idx=0,
                                offset=0,
                                length=1048576,
                                message_id=message_id,
                                channel_id=9001,
                                status=LIB_PART_VERIFIED,
                            )
                        )
            # Two immutable manifest generations for job 42.  The older
            # generation exercises every restore-preview category; the newer
            # one is smaller and must remain selectable as an exact generation.
            def manifest_part(
                *,
                idx: int,
                offset: int,
                length: int,
                message_id: int,
                channel_id: int,
                document_id: int,
                document_size: int,
                remote_account_id: int,
            ) -> dict:
                return {
                    "idx": idx,
                    "offset": offset,
                    "length": length,
                    "message_id": message_id,
                    "channel_id": channel_id,
                    "document_id": document_id,
                    "document_size": document_size,
                    "remote_account_id": remote_account_id,
                }

            versioned_part = manifest_part(
                idx=0,
                offset=0,
                length=1048576,
                message_id=942024,
                channel_id=9001,
                document_id=900001,
                document_size=1048576,
                remote_account_id=account.id,
            )
            batch_part = manifest_part(
                idx=0,
                offset=0,
                length=1048576,
                message_id=942021,
                channel_id=9001,
                document_id=900011,
                document_size=1048576,
                remote_account_id=account.id,
            )
            added_part = manifest_part(
                idx=0,
                offset=0,
                length=2048,
                message_id=942900,
                channel_id=9001,
                document_id=900030,
                document_size=2048,
                remote_account_id=account.id,
            )
            unknown_part = manifest_part(
                idx=0,
                offset=0,
                length=2048,
                message_id=942901,
                channel_id=9001,
                document_id=900031,
                document_size=2048,
                remote_account_id=account.id,
            )
            dup_part = manifest_part(
                idx=0,
                offset=0,
                length=1024,
                message_id=942902,
                channel_id=9001,
                document_id=900032,
                document_size=1024,
                remote_account_id=account.id,
            )
            invalid_part = manifest_part(
                idx=0,
                offset=0,
                length=1024,
                message_id=942903,
                channel_id=9001,
                document_id=900033,
                document_size=1024,
                remote_account_id=account.id,
            )
            gen2_part = manifest_part(
                idx=0,
                offset=0,
                length=512,
                message_id=942904,
                channel_id=9001,
                document_id=900034,
                document_size=512,
                remote_account_id=account.id,
            )
            manifests = {
                1: {
                    "format": "tgcopy-library-manifest/1",
                    "library_id": library.id,
                    "library_name": library.name,
                    "job_id": 42,
                    "manifest_uuid": "60000000-0000-4000-8000-000000000001",
                    "generation": 1,
                    "created_at": utc_iso(stamp),
                    "files": [
                        {
                            "rel_path": "Shows/TASK-42/versioned.mkv",
                            "size": 1048576,
                            "sha256": "a" * 64,
                            "version_uuid": "11111111-2222-4333-8444-555555555555",
                            "hash_provenance": "original_local_bound",
                            "mime": "video/x-matroska",
                            "parts": [versioned_part],
                        },
                        {
                            "rel_path": "Shows/TASK-42/batch-target.mkv",
                            "size": 1048576,
                            "sha256": "b" * 64,
                            "version_uuid": "44444444-2222-4333-8444-555555555555",
                            "hash_provenance": "original_local_bound",
                            "mime": "video/x-matroska",
                            "parts": [batch_part],
                        },
                        {
                            "rel_path": "Shows/TASK-42/restore-added.mkv",
                            "size": 2048,
                            "sha256": "c" * 64,
                            "version_uuid": "aaaaaaaa-2222-4333-8444-555555555555",
                            "hash_provenance": "original_local_bound",
                            "mime": "video/x-matroska",
                            "parts": [added_part],
                        },
                        {
                            "rel_path": "Shows/TASK-42/restore-unknown.mkv",
                            "size": 2048,
                            "sha256": "",
                            "version_uuid": "bbbbbbbb-2222-4333-8444-555555555555",
                            "hash_provenance": "absent",
                            "mime": "video/x-matroska",
                            "parts": [unknown_part],
                        },
                        {"rel_path": "Shows/TASK-42/video-0.mkv", "tombstone": True},
                        {
                            "rel_path": "Shows/TASK-42/restore-dup.mkv",
                            "size": 1024,
                            "sha256": "d" * 64,
                            "version_uuid": "cccccccc-2222-4333-8444-555555555555",
                            "hash_provenance": "original_local_bound",
                            "mime": "video/x-matroska",
                            "parts": [dup_part],
                        },
                        {
                            "rel_path": "Shows/TASK-42/restore-dup.mkv",
                            "size": 1024,
                            "sha256": "d" * 64,
                            "version_uuid": "cccccccc-2222-4333-8444-555555555555",
                            "hash_provenance": "original_local_bound",
                            "mime": "video/x-matroska",
                            "parts": [dup_part],
                        },
                        {
                            "rel_path": "Shows/TASK-42/restore-invalid.mkv",
                            "size": 1024,
                            "sha256": "not-a-sha",
                            "version_uuid": "dddddddd-2222-4333-8444-555555555555",
                            "hash_provenance": "original_local_bound",
                            "mime": "video/x-matroska",
                            "parts": [invalid_part],
                        },
                    ],
                },
                2: {
                    "format": "tgcopy-library-manifest/1",
                    "library_id": library.id,
                    "library_name": library.name,
                    "job_id": 42,
                    "manifest_uuid": "60000000-0000-4000-8000-000000000002",
                    "generation": 2,
                    "created_at": utc_iso(stamp),
                    "files": [
                        {
                            "rel_path": "Shows/TASK-42/versioned.mkv",
                            "size": 1048576,
                            "sha256": "a" * 64,
                            "version_uuid": "11111111-2222-4333-8444-555555555555",
                            "hash_provenance": "original_local_bound",
                            "mime": "video/x-matroska",
                            "parts": [versioned_part],
                        },
                        {
                            "rel_path": "Shows/TASK-42/gen2-added.mkv",
                            "size": 512,
                            "sha256": "e" * 64,
                            "version_uuid": "eeeeeeee-2222-4333-8444-555555555555",
                            "hash_provenance": "original_local_bound",
                            "mime": "video/x-matroska",
                            "parts": [gen2_part],
                        },
                    ],
                },
                3: {
                    "format": "tgcopy-library-manifest/1",
                    "library_id": library.id,
                    "library_name": library.name,
                    "job_id": 42,
                    "manifest_uuid": "60000000-0000-4000-8000-000000000003",
                    "generation": 3,
                    "created_at": utc_iso(stamp),
                    "files": [
                        {
                            "rel_path": f"Shows/TASK-42/page-{index:02d}.mkv",
                            "size": 1024,
                            "sha256": f"{index:064x}",
                            "version_uuid": f"{0x10000000 + index:08x}-2222-4333-8444-555555555555",
                            "hash_provenance": "original_local_bound",
                            "mime": "video/x-matroska",
                            "parts": [
                                manifest_part(
                                    idx=0,
                                    offset=0,
                                    length=1024,
                                    message_id=9007199254740993 if index == 30 else 943000 + index,
                                    channel_id=9001,
                                    document_id=9223372036854775807 if index == 30 else 901000 + index,
                                    document_size=1024,
                                    remote_account_id=account.id,
                                )
                            ],
                        }
                        for index in range(1, 31)
                    ],
                },
            }
            for generation, payload in manifests.items():
                text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True)
                raw = text.encode("utf-8")
                session.add(
                    LibraryManifestGeneration(
                        job_id=42,
                        generation=generation,
                        uuid=payload["manifest_uuid"],
                        payload=text,
                        sha256=hashlib.sha256(raw).hexdigest(),
                        size=len(raw),
                        source_hash="f" * 64,
                        manifest_created_at=stamp,
                        state="sent",
                        random_id=0,
                        message_id=900042,
                        document_id=900100,
                        peer_id=9001,
                        document_dc_id=2,
                        document_size=len(raw),
                        created_at=stamp,
                        updated_at=stamp,
                    )
                )
        await db.close()

    asyncio.run(seed())

    runtime_dir = data_dir / "runtime"
    runtime_dir.mkdir(parents=True, exist_ok=True)
    runtime_now = int(time.time())
    runtime_dir.joinpath("summary.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "generated_at": runtime_now,
                "source": "e2e-fixture",
                "qb": {
                    "count": 5,
                    "active_content": 1,
                    "stalled": 0,
                    "active_meta": 1,
                    "waiting": 3,
                    "other": 0,
                    "zero_progress": 2,
                    "progress_unknown": 0,
                    "availability_zero": 2,
                    "availability_unknown": 0,
                    "downloaded_bytes": 1048576,
                    "delta_downloaded_bytes": 524288,
                    "speed_bytes": 1048576,
                    "speed_coverage": 1.0,
                    "speed_elapsed_seconds": 60,
                    "total_size_bytes": 8388608,
                },
                "guard": {
                    "free_bytes": 32000000000,
                    "room_bytes": 11000000000,
                    "reserve_bytes": 20431323955,
                    "staged_bytes": 14000000000,
                    "active": 1,
                    "waiting": 3,
                    "blocked": 0,
                    "torrents": 5,
                },
                "budget": {
                    "enabled": True,
                    "max_day": 24,
                    "used_count": 2,
                    "max_bytes": 53687091200,
                    "used_bytes": 1000000,
                    "pending_bytes": 0,
                    "remaining_bytes": 53686091200,
                    "blocked": False,
                    "reason": None,
                },
                "pipeline": {"jobs_24h": 18, "sent_24h": 18, "failed_24h": 0},
                "event_ledger": {"handoff_committed_24h": 13, "coverage_start": runtime_now - 3600},
                "sources": {
                    "qb": {"status": "fresh", "as_of": runtime_now, "age_seconds": 0, "reason": None},
                    "guard": {"status": "fresh", "as_of": runtime_now, "age_seconds": 0, "reason": None},
                    "reaper": {"status": "fresh", "as_of": runtime_now, "age_seconds": 0, "reason": None},
                    "env": {"status": "fresh", "as_of": runtime_now, "age_seconds": 0, "reason": None},
                    "pipeline": {"status": "fresh", "as_of": runtime_now, "age_seconds": 0, "reason": None},
                    "events": {"status": "fresh", "as_of": runtime_now, "age_seconds": 0, "reason": None},
                    "budget": {"status": "fresh", "as_of": runtime_now, "age_seconds": 0, "reason": None},
                    "review": {"status": "fresh", "as_of": runtime_now, "age_seconds": 0, "reason": None},
                },
                "review": {
                    "status": "fresh",
                    "as_of": runtime_now,
                    "count": 5,
                    "shown": 3,
                    "media_files": 5,
                    "logical_bytes": 17856098202,
                    "logical_bytes_complete": True,
                    "complete": True,
                    "exclusive_bytes": None,
                    "physical_status": "unknown",
                    "categories": {
                        "metadata_missing": 2,
                        "organize_failed": 0,
                        "processing": 0,
                        "failed_other": 1,
                        "unknown": 2,
                    },
                    "oldest_wait_seconds": 172800,
                    "items": [
                        {
                            "id": "r0a1b2c3d4e5f",
                            "category": "metadata_missing",
                            "files": 1,
                            "logical_bytes": 3410953761,
                            "wait_seconds": 172800,
                            "identity_verified": False,
                            "task_id": 48500,
                            "task_type": "SCRAPE",
                            "task_status": "FAILED",
                            "task_finished_at": runtime_now - 172800,
                            "task_root_id": 48498,
                            "task_chain_state": "metadata_missing",
                            "task_evidence": "task-chain",
                            "recovery_available": False,
                            "recovery_condition": "requires-metadata-source",
                            "extra_write_bytes": None,
                            "source_retained": True,
                            "cleanup_confirmed": False,
                            "receipt_stage": "diagnosis",
                        },
                        {
                            "id": "r1b2c3d4e5f6a",
                            "category": "unknown",
                            "files": 1,
                            "logical_bytes": 1827005487,
                            "wait_seconds": 86400,
                            "identity_verified": False,
                            "task_id": 49286,
                            "task_type": "ORGANIZE",
                            "task_status": "DONE",
                            "task_finished_at": runtime_now - 86400,
                            "task_root_id": 49284,
                            "task_chain_state": "ambiguous",
                            "task_evidence": "ambiguous",
                            "recovery_available": False,
                            "recovery_condition": "insufficient-evidence",
                            "extra_write_bytes": None,
                            "source_retained": True,
                            "cleanup_confirmed": False,
                            "receipt_stage": "diagnosis",
                        },
                        {
                            "id": "r2c3d4e5f6a7b",
                            "category": "failed_other",
                            "files": 1,
                            "logical_bytes": 2760333483,
                            "wait_seconds": 43200,
                            "identity_verified": False,
                            "task_id": 51229,
                            "task_type": "SCRAPE",
                            "task_status": "FAILED",
                            "task_finished_at": runtime_now - 43200,
                            "task_root_id": 51228,
                            "task_chain_state": "failed_other",
                            "task_evidence": "task-chain",
                            "recovery_available": False,
                            "recovery_condition": "requires-source-investigation",
                            "extra_write_bytes": None,
                            "source_retained": True,
                            "cleanup_confirmed": False,
                            "receipt_stage": "diagnosis",
                        },
                    ],
                },
                "capacity": {
                    "as_of": runtime_now,
                    "free_bytes": 32000000000,
                    "room_bytes": 11000000000,
                    "reserve_bytes": 20431323955,
                    "staged_bytes": 14000000000,
                    "slots": 1,
                    "active": 1,
                    "candidate_count": 4,
                    "capacity_fit_count": 2,
                    "startable_count": 0,
                    "smallest_left_bytes": 5242880,
                    "gap_bytes": 0,
                    "blocked_reasons": {"slot": 2, "capacity": 2},
                },
                "queue": {
                    "total": 5,
                    "shown": 3,
                    "items": [
                        {
                            "id": "a1b2c3d4e5f6",
                            "state": "downloading",
                            "phase": "downloading",
                            "wait_reason": "downloading",
                            "progress": 0.42,
                            "left_bytes": 5242880,
                            "downloaded_bytes": 3145728,
                            "speed_bytes": 1048576,
                            "seeds": 8,
                            "availability": 3.5,
                            "probe_active_seconds": 900,
                            "added_at": runtime_now - 600,
                        },
                        {
                            "id": "task-2",
                            "state": "metaDL",
                            "phase": "metadata",
                            "wait_reason": "metadata",
                            "progress": None,
                            "left_bytes": 0,
                            "downloaded_bytes": 0,
                            "speed_bytes": 0,
                            "seeds": 0,
                            "availability": 0.0,
                            "probe_active_seconds": 600,
                            "added_at": runtime_now - 500,
                        },
                        {
                            "id": "task-3",
                            "state": "stoppedDL",
                            "phase": "waiting",
                            "wait_reason": "guard-waiting",
                            "progress": 0.1,
                            "left_bytes": 1000000,
                            "downloaded_bytes": 100000,
                            "speed_bytes": 0,
                            "seeds": 0,
                            "availability": 0.0,
                            "probe_active_seconds": 0,
                            "added_at": runtime_now - 400,
                        },
                    ],
                },
            }
        ),
        encoding="utf-8",
    )

    # External Telegram is unavailable in this disposable fixture.  Keep the
    # real probe queue, validation, persistence and worker path; substitute
    # only the Telegram metadata boundary so the UI can exercise both a match
    # (current) and a mismatch (candidate) without touching any network.
    import types as _types

    from app.library import jobs as _library_jobs
    from app.library import remote_probe as _remote_probe

    _real_library_runtime = _library_jobs.library_runtime

    async def _fixture_note_flood(seconds):
        return None

    def _fixture_library_runtime(runtimes, account_id):
        task = asyncio.current_task()
        if task is not None and task.get_name() == "library-remote-probe":
            return _types.SimpleNamespace(
                account_id=int(account_id),
                client=object(),
                throttled_for=lambda: 0.0,
                note_flood=_fixture_note_flood,
            )
        return _real_library_runtime(runtimes, account_id)

    async def _fixture_fetch_metadata(runtime, snapshot, part):
        if snapshot.target_role == "candidate" and snapshot.version_uuid.startswith("22222222"):
            raise _remote_probe.ProbeFailure("mismatch", "fixture: 远端文档大小与候选记录不一致")
        if snapshot.target_role == "candidate" and snapshot.version_uuid.startswith("55555555"):
            raise _remote_probe.ProbeFailure("missing", "fixture: 远端消息不存在")
        return None

    _library_jobs.library_runtime = _fixture_library_runtime
    _remote_probe.fetch_remote_metadata = _fixture_fetch_metadata

    app = create_app(settings)
    runtime_dir.joinpath("lifecycle.json").write_text(
        json.dumps(
            {
                "schema_version": 1,
                "generated_at": runtime_now,
                "coverage_start": 1700000000,
                "jobs": [
                    {
                        "job_id": 42,
                        "torrent_hash": "a1b2c3d4e5f6" * 3 + "a1b2",
                        "torrent_hash_short": "a1b2c3d4e5f6",
                        "generation": 1700000000,
                        "accepted_at": 1700000000,
                        "probe_at": 1700000010,
                        "completed_at": 1700003600,
                        "handoff_at": 1700003600,
                        "organize": {
                            "state": "unknown",
                            "evidence": "missing-identity",
                            "at": 0,
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    uvicorn.run(app, host="127.0.0.1", port=args.port, log_level="warning")


if __name__ == "__main__":
    main()
