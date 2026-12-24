"""066: restore preview resource ownership, offload and download contract regressions."""
from __future__ import annotations

import asyncio
import gc
import hashlib
import json
import socket
import threading
import time
from datetime import datetime
from types import SimpleNamespace

import pytest
from app.db.models import Account, Library, LibraryJob, LibraryManifestGeneration
from app.library import restore_preview
from app.library.restore_preview import (
    Material,
    MaterialIdentity,
    RestorePreviewError,
    _preview_admission,
    _run_preview_cpu,
    download_manifest,
    preview_manifest,
    preview_report,
    shutdown_preview_workers,
    start_preview_workers,
)

MiB = 1024 * 1024
MANIFEST_FORMAT = "tgcopy-library-manifest/1"
T1 = datetime(2026, 12, 21, 1, 2, 3)


def _settings(**overrides):
    base = dict(
        restore_preview_cpu_concurrency=1,
        restore_preview_cpu_timeout=5.0,
        restore_preview_cpu_waiters=0,
        restore_preview_admission_concurrency=1,
        restore_preview_admission_waiters=0,
        restore_preview_admission_reserve_bytes=8 * MiB,
        restore_preview_admission_max_bytes=16 * MiB,
        restore_preview_admission_timeout=0.5,
        restore_preview_total_timeout=60.0,
        restore_manifest_engine="python",
    )
    base.update(overrides)
    return SimpleNamespace(**base)


def _material(**overrides):
    values = dict(
        source="ledger",
        generation_id=1,
        job_id=42,
        generation=1,
        uuid="60000000-0000-4000-8000-000000000001",
        sha256="a" * 64,
        size=2,
        state="sent",
        source_hash="f" * 64,
        manifest_created_at=T1,
        created_at=T1,
        job_created_at=T1,
        job_status="done",
        job_kind="upload",
        has_payload=True,
        receipt_complete=True,
        is_current_pointer=True,
        preview_ready=True,
        receipt={},
        payload="{}",
    )
    values.update(overrides)
    return Material(**values)


def _fake_library():
    return SimpleNamespace(id=4, name="restore", account_id=1, channel_id=7001)


def _fake_job():
    return SimpleNamespace(id=42)


async def _wait_until(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        await asyncio.sleep(0.01)
    return predicate()


@pytest.fixture(autouse=True)
def _preview_lifecycle():
    restore_preview.start_preview_workers()
    yield
    restore_preview.shutdown_preview_workers()


@pytest.mark.asyncio
async def test_cancelled_request_keeps_admission_until_worker_finishes(monkeypatch):
    monkeypatch.setattr(restore_preview, "get_settings", lambda: _settings())
    entered = threading.Event()
    release = threading.Event()

    def work():
        entered.set()
        assert release.wait(3)
        return "done"

    async def request():
        async with _preview_admission() as lease:
            await _run_preview_cpu(work, lease=lease)

    task = asyncio.create_task(request())
    assert await _wait_until(entered.is_set)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    state = restore_preview._admission_state(asyncio.get_running_loop())
    assert state.active == 1
    assert state.reserved == 8 * MiB
    with pytest.raises(RestorePreviewError) as raised:
        async with _preview_admission():
            pass
    assert raised.value.status_code == 503

    release.set()
    assert await _wait_until(lambda: state.active == 0)
    assert state.reserved == 0
    async with _preview_admission():
        pass


@pytest.mark.asyncio
async def test_queued_cancel_releases_only_its_own_reservation(monkeypatch):
    settings = _settings(
        restore_preview_cpu_concurrency=1,
        restore_preview_cpu_waiters=1,
        restore_preview_admission_concurrency=2,
        restore_preview_admission_waiters=1,
        restore_preview_admission_max_bytes=16 * MiB,
        restore_preview_admission_timeout=2.0,
    )
    monkeypatch.setattr(restore_preview, "get_settings", lambda: settings)
    entered = threading.Event()
    release = threading.Event()

    def work():
        entered.set()
        assert release.wait(3)
        return "done"

    async def request():
        async with _preview_admission() as lease:
            return await _run_preview_cpu(work, lease=lease)

    first = asyncio.create_task(request())
    assert await _wait_until(entered.is_set)
    second = asyncio.create_task(request())
    assert await _wait_until(lambda: restore_preview._admission_state(asyncio.get_running_loop()).active == 2)
    await asyncio.sleep(0.05)

    second.cancel()
    with pytest.raises(asyncio.CancelledError):
        await second

    state = restore_preview._admission_state(asyncio.get_running_loop())
    assert await _wait_until(lambda: state.active == 1)
    assert state.reserved == 8 * MiB

    # A new request can use the released slot/reservation while the first worker still runs.
    third = asyncio.create_task(request())
    assert await _wait_until(lambda: state.active == 2)
    release.set()
    assert await first == "done"
    assert await third == "done"
    assert await _wait_until(lambda: state.active == 0)
    assert state.reserved == 0


@pytest.mark.asyncio
async def test_shutdown_wakes_queued_zero_timeout_waiter(monkeypatch):
    settings = _settings(
        restore_preview_cpu_concurrency=1,
        restore_preview_cpu_timeout=0,
        restore_preview_cpu_waiters=1,
        restore_preview_admission_concurrency=2,
        restore_preview_admission_max_bytes=16 * MiB,
        restore_preview_admission_timeout=2.0,
    )
    monkeypatch.setattr(restore_preview, "get_settings", lambda: settings)
    entered = threading.Event()
    release = threading.Event()

    def work():
        entered.set()
        assert release.wait(3)
        return "done"

    first = asyncio.create_task(_run_preview_cpu(work))
    assert await _wait_until(entered.is_set)
    queued = asyncio.create_task(_run_preview_cpu(lambda: "queued"))
    await asyncio.sleep(0.05)

    shutdown_preview_workers()
    with pytest.raises(RestorePreviewError) as raised:
        await asyncio.wait_for(queued, timeout=1.5)
    assert raised.value.status_code == 503
    assert raised.value.detail["code"] == "preview_busy"
    assert raised.value.retry_after == 5

    release.set()
    assert await first == "done"
    start_preview_workers()


@pytest.mark.asyncio
async def test_inner_timeout_error_is_not_reported_as_busy(monkeypatch):
    settings = _settings(restore_preview_total_timeout=1.0)
    monkeypatch.setattr(restore_preview, "get_settings", lambda: settings)

    async def boom(*args, **kwargs):
        raise TimeoutError("inner component timeout")

    monkeypatch.setattr(restore_preview, "load_material", boom)
    with pytest.raises(TimeoutError, match="inner component timeout"):
        await preview_manifest(object(), 4, MaterialIdentity())


@pytest.mark.asyncio
async def test_download_manifest_verifies_in_worker_thread(monkeypatch):
    settings = _settings(restore_preview_admission_max_bytes=64 * MiB)
    monkeypatch.setattr(restore_preview, "get_settings", lambda: settings)
    thread_ids = []

    async def fake_load(session, library_id, identity):
        return _material(), _fake_library(), _fake_job()

    def fake_verify(material, library, job):
        thread_ids.append(threading.get_ident())
        time.sleep(0.05)
        return b"raw-bytes", {"engine": "python"}, {"data": {}}, None

    monkeypatch.setattr(restore_preview, "load_material", fake_load)
    monkeypatch.setattr(restore_preview, "_verify_manifest_bytes", fake_verify)
    raw, filename, lease = await download_manifest(object(), 4, MaterialIdentity())
    assert thread_ids and thread_ids[0] != threading.get_ident()
    assert raw == b"raw-bytes"
    assert filename.endswith("-manifest.json")
    lease.release_hold_from_any_thread()


@pytest.mark.asyncio
async def test_preview_report_serialization_runs_in_worker_thread(monkeypatch):
    settings = _settings(restore_preview_admission_max_bytes=64 * MiB)
    monkeypatch.setattr(restore_preview, "get_settings", lambda: settings)
    report = {
        "report_version": 1,
        "result": "clean",
        "material": {
            "source": "ledger",
            "generation_id": 1,
            "job_id": 42,
            "generation": 1,
            "uuid": "60000000-0000-4000-8000-000000000001",
            "sha256": "a" * 64,
            "size": 2,
            "state": "sent",
            "source_hash": "f" * 64,
        },
        "summary": {"total": 0},
    }

    async def fake_manifest(*args, **kwargs):
        return report

    async def fake_admitted(*args, **kwargs):
        return report

    monkeypatch.setattr(restore_preview, "preview_manifest", fake_manifest)
    monkeypatch.setattr(restore_preview, "_preview_manifest_admitted", fake_admitted)
    original_dumps = json.dumps
    dump_threads = []

    def tracked_dumps(*args, **kwargs):
        dump_threads.append(threading.get_ident())
        return original_dumps(*args, **kwargs)

    monkeypatch.setattr(restore_preview.json, "dumps", tracked_dumps)
    raw, filename, lease = await preview_report(object(), 4, MaterialIdentity())
    assert dump_threads and dump_threads[0] != threading.get_ident()
    assert json.loads(raw)["report_version"] == 1
    assert filename.endswith("-restore-report.json")
    lease.release_hold_from_any_thread()


def test_download_endpoints_set_retry_after(client, admin, monkeypatch):
    async def busy(*args, **kwargs):
        raise RestorePreviewError(503, "preview_busy", "预演计算资源繁忙，请稍后重试。", retry_after=5)

    monkeypatch.setattr(restore_preview, "download_manifest", busy)
    monkeypatch.setattr(restore_preview, "preview_report", busy)
    params = {
        "source": "ledger",
        "generation_id": 1,
        "job_id": 42,
        "generation": 1,
        "expected_uuid": "60000000-0000-4000-8000-000000000001",
        "expected_sha256": "a" * 64,
    }
    for path in (
        "/api/library/libraries/4/restore-manifests/download",
        "/api/library/libraries/4/restore-preview/report",
    ):
        response = client.get(path, params=params)
        assert response.status_code == 503, response.text
        assert response.headers.get("retry-after") == "5"
        assert response.json()["detail"]["code"] == "preview_busy"


def _payload(library_id, job_id, generation, uuid, created_at, files):
    return json.dumps(
        {
            "format": MANIFEST_FORMAT,
            "library_id": library_id,
            "library_name": "恢复预演库",
            "job_id": job_id,
            "manifest_uuid": uuid,
            "generation": generation,
            "created_at": created_at,
            "files": files,
        },
        ensure_ascii=False,
        indent=2,
        sort_keys=True,
    )


def test_download_manifest_preserves_raw_bytes_and_64bit_ids(client, admin):
    big_message = 9007199254740993
    big_document = 9007199254740995
    files = [
        {
            "rel_path": "big.mkv",
            "size": 10,
            "sha256": "1" * 64,
            "hash_provenance": "original_local_bound",
            "version_uuid": "00000000-0000-4000-8000-000000000000",
            "mime": "video/x-matroska",
            "part_count": 1,
            "parts": [
                {
                    "idx": 0,
                    "offset": 0,
                    "length": 10,
                    "message_id": big_message,
                    "channel_id": 7001,
                    "document_id": big_document,
                    "document_dc_id": 2,
                    "document_size": 10,
                    "remote_account_id": 1,
                }
            ],
        }
    ]
    # Discover the ids first with a placeholder library/job, then rebuild with real ids.
    # The manifest scope must match the seeded library/job, so seed in two phases.
    async def seed_two_phase():
        async with client.app.state.db.write() as session:
            account = Account(phone="+10006601", status="online")
            session.add(account)
            await session.flush()
            library = Library(
                name="恢复预演库",
                account_id=account.id,
                channel_id=7001,
                root="/srv/restore-root",
                verify_mode="sample",
            )
            session.add(library)
            await session.flush()
            job = LibraryJob(
                library_id=library.id,
                kind="upload",
                status="done",
                manifest_state="sent",
                manifest_generation=1,
                manifest_uuid="60000000-0000-4000-8000-000000000001",
                manifest_created_at=T1,
                manifest_payload="",
                manifest_sha256="",
                manifest_size=0,
            )
            session.add(job)
            await session.flush()
            payload = _payload(
                library.id,
                job.id,
                1,
                "60000000-0000-4000-8000-000000000001",
                T1.isoformat() + "Z",
                files,
            )
            raw = payload.encode("utf-8")
            generation = LibraryManifestGeneration(
                job_id=job.id,
                generation=1,
                uuid="60000000-0000-4000-8000-000000000001",
                payload=payload,
                sha256=hashlib.sha256(raw).hexdigest(),
                size=len(raw),
                source_hash="f" * 64,
                manifest_created_at=T1,
                state="sent",
                message_id=5001,
                document_id=6001,
                peer_id=7001,
                document_dc_id=2,
                document_size=len(raw),
            )
            session.add(generation)
            await session.flush()
            return {
                "library_id": library.id,
                "job_id": job.id,
                "generation_id": generation.id,
                "payload": payload,
                "uuid": "60000000-0000-4000-8000-000000000001",
            }

    ids = client.portal.call(seed_two_phase)
    params = {
        "source": "ledger",
        "generation_id": ids["generation_id"],
        "job_id": ids["job_id"],
        "generation": 1,
        "expected_uuid": ids["uuid"],
        "expected_sha256": hashlib.sha256(ids["payload"].encode("utf-8")).hexdigest(),
    }
    base = f"/api/library/libraries/{ids['library_id']}"
    response = client.get(f"{base}/restore-manifests/download", params=params)
    assert response.status_code == 200, response.text
    assert response.content == ids["payload"].encode("utf-8")
    assert str(big_message) in response.text
    assert str(big_document) in response.text
    assert response.headers["content-type"].startswith("application/json")
    assert "attachment" in response.headers["content-disposition"]
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-content-type-options"] == "nosniff"

    report = client.get(f"{base}/restore-preview/report", params=params)
    assert report.status_code == 200, report.text
    body = json.loads(report.content)
    assert body["material"]["checksum_state"] == "verified"
    assert "restore-report.json" in report.headers["content-disposition"]

def _compact_files(file_count, part_count):
    files = []
    per, extra = divmod(part_count, file_count)
    for i in range(file_count):
        pc = per + (1 if i < extra else 0)
        parts = []
        for j in range(pc):
            parts.append(
                {
                    "idx": j,
                    "offset": j * 10,
                    "length": 10,
                    "message_id": 9_000_000_000 + i * 100 + j,
                    "channel_id": 7001,
                    "document_id": 1_000_000 + i * 100 + j,
                    "document_dc_id": 2,
                    "document_size": 10,
                    "remote_account_id": 1,
                }
            )
        files.append(
            {
                "rel_path": f"Shows/{i:05d}/episode.mkv",
                "size": 10 * pc,
                "sha256": "1" * 64,
                "hash_provenance": "original_local_bound",
                "version_uuid": f"00000000-0000-4000-8000-{i:012x}",
                "mime": "video/x-matroska",
                "part_count": pc,
                "parts": parts,
            }
        )
    return files


def _compact_payload(library_id, job_id, generation, uuid, files, library_name="恢复预演库"):
    return json.dumps(
        {
            "format": MANIFEST_FORMAT,
            "library_id": library_id,
            "library_name": library_name,
            "job_id": job_id,
            "manifest_uuid": uuid,
            "generation": generation,
            "created_at": T1.isoformat() + "Z",
            "files": files,
        },
        ensure_ascii=False,
        separators=(",", ":"),
    )


async def _seed_manifest(
    client,
    files,
    *,
    generation=1,
    uuid="60000000-0000-4000-8000-000000000001",
    size_override=None,
    sha_override=None,
    library_name="恢复预演库",
):
    async with client.app.state.db.write() as session:
        account = Account(phone=f"+1999{time.time_ns() % 10_000_000_000:010d}", status="online")
        session.add(account)
        await session.flush()
        library = Library(
            name="恢复预演库",
            account_id=account.id,
            channel_id=7001,
            root="/srv/restore-root",
            verify_mode="sample",
        )
        session.add(library)
        await session.flush()
        job = LibraryJob(
            library_id=library.id,
            kind="upload",
            status="done",
            manifest_state="sent",
            manifest_generation=generation,
            manifest_uuid=uuid,
            manifest_created_at=T1,
            manifest_payload="",
            manifest_sha256="",
            manifest_size=0,
        )
        session.add(job)
        await session.flush()
        payload = _compact_payload(
            library.id, job.id, generation, uuid, files, library_name=library_name
        )
        raw = payload.encode("utf-8")
        sha256 = sha_override or hashlib.sha256(raw).hexdigest()
        row = LibraryManifestGeneration(
            job_id=job.id,
            generation=generation,
            uuid=uuid,
            payload=payload,
            sha256=sha256,
            size=len(raw) if size_override is None else size_override,
            source_hash="f" * 64,
            manifest_created_at=T1,
            state="sent",
            message_id=5001,
            document_id=6001,
            peer_id=7001,
            document_dc_id=2,
            document_size=len(raw),
        )
        session.add(row)
        await session.flush()
        return {
            "library_id": int(library.id),
            "job_id": int(job.id),
            "generation_id": int(row.id),
            "uuid": uuid,
            "sha256": sha256,
            "raw": raw,
        }


def _restore_params(ids):
    return {
        "source": "ledger",
        "generation_id": ids["generation_id"],
        "job_id": ids["job_id"],
        "generation": 1,
        "expected_uuid": ids["uuid"],
        "expected_sha256": ids["sha256"],
    }


def _assert_restore_download_headers(response):
    assert response.headers["content-type"].startswith("application/json")
    assert "attachment" in response.headers["content-disposition"]
    assert response.headers["cache-control"] == "private, no-store"
    assert response.headers["x-content-type-options"] == "nosniff"


@pytest.mark.asyncio
async def test_repeated_cancel_and_completion_race_do_not_leak_admission(monkeypatch):
    settings = _settings(restore_preview_cpu_timeout=5.0)
    monkeypatch.setattr(restore_preview, "get_settings", lambda: settings)
    state = restore_preview._admission_state(asyncio.get_running_loop())

    for _ in range(3):
        entered = threading.Event()
        release = threading.Event()

        def work(entered=entered, release=release):
            entered.set()
            assert release.wait(3)
            return "done"

        async def request():
            async with _preview_admission() as lease:
                return await _run_preview_cpu(work, lease=lease)

        task = asyncio.create_task(request())
        assert await _wait_until(entered.is_set)
        task.cancel()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert state.active == 1
        assert state.reserved == 8 * MiB
        release.set()
        assert await _wait_until(lambda: state.active == 0 and state.reserved == 0)

    # Let a worker finish at the same instant the request is cancelled; either
    # outcome is valid, but the lease must be released exactly once.
    for _ in range(3):
        entered = threading.Event()
        release = threading.Event()

        def work_race(entered=entered, release=release):
            entered.set()
            assert release.wait(3)
            return "done"

        async def request_race():
            async with _preview_admission() as lease:
                return await _run_preview_cpu(work_race, lease=lease)

        task = asyncio.create_task(request_race())
        assert await _wait_until(entered.is_set)
        release.set()
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
        assert await _wait_until(lambda: state.active == 0 and state.reserved == 0)


@pytest.mark.asyncio
async def test_two_admitted_requests_hold_two_reservations_and_queue_full(monkeypatch):
    settings = _settings(
        restore_preview_cpu_concurrency=2,
        restore_preview_cpu_waiters=0,
        restore_preview_admission_concurrency=2,
        restore_preview_admission_waiters=0,
        restore_preview_admission_max_bytes=16 * MiB,
    )
    monkeypatch.setattr(restore_preview, "get_settings", lambda: settings)
    entered = threading.Event()
    release = threading.Event()
    count_lock = threading.Lock()
    entered_count = [0]

    def work():
        with count_lock:
            entered_count[0] += 1
            if entered_count[0] == 2:
                entered.set()
        assert release.wait(3)
        return "done"

    async def request():
        async with _preview_admission() as lease:
            return await _run_preview_cpu(work, lease=lease)

    first = asyncio.create_task(request())
    second = asyncio.create_task(request())
    assert await _wait_until(entered.is_set)
    state = restore_preview._admission_state(asyncio.get_running_loop())
    assert state.active == 2
    assert state.reserved == 16 * MiB
    with pytest.raises(RestorePreviewError) as raised:
        async with _preview_admission():
            pass
    assert raised.value.status_code == 503
    assert raised.value.detail["code"] == "preview_busy"
    release.set()
    assert await first == "done"
    assert await second == "done"
    assert await _wait_until(lambda: state.active == 0 and state.reserved == 0)


@pytest.mark.asyncio
async def test_worker_failure_releases_admission_lease(monkeypatch):
    monkeypatch.setattr(restore_preview, "get_settings", lambda: _settings())

    def boom():
        raise RuntimeError("worker boom")

    async def request():
        async with _preview_admission() as lease:
            return await _run_preview_cpu(boom, lease=lease)

    with pytest.raises(RuntimeError, match="worker boom"):
        await request()
    state = restore_preview._admission_state(asyncio.get_running_loop())
    assert state.active == 0
    assert state.reserved == 0
    async with _preview_admission():
        pass


@pytest.mark.asyncio
async def test_result_buffer_lease_holds_admission_until_freed(monkeypatch):
    settings = _settings(restore_preview_admission_max_bytes=64 * MiB)
    monkeypatch.setattr(restore_preview, "get_settings", lambda: settings)
    report = {
        "report_version": 1,
        "result": "clean",
        "material": {
            "source": "ledger",
            "generation_id": 1,
            "job_id": 42,
            "generation": 1,
            "uuid": "60000000-0000-4000-8000-000000000001",
            "sha256": "a" * 64,
            "size": 2,
            "state": "sent",
            "source_hash": "f" * 64,
        },
    }

    async def fake_admitted(*args, **kwargs):
        return report

    monkeypatch.setattr(restore_preview, "_preview_manifest_admitted", fake_admitted)
    handle = await preview_manifest(object(), 4, MaterialIdentity())
    state = restore_preview._admission_state(asyncio.get_running_loop())
    assert state.active == 1
    assert state.reserved == 8 * MiB
    handle.close()
    handle.close()  # idempotent explicit release, no GC needed
    assert await _wait_until(lambda: state.active == 0 and state.reserved == 0)

    async def fake_load(session, library_id, identity):
        return _material(), _fake_library(), _fake_job()

    def fake_verify(material, library, job):
        return b"raw-bytes", {"engine": "python"}, {"data": {}}, None

    monkeypatch.setattr(restore_preview, "load_material", fake_load)
    monkeypatch.setattr(restore_preview, "_verify_manifest_bytes", fake_verify)
    raw, _filename, lease = await download_manifest(object(), 4, MaterialIdentity())
    assert state.active == 1
    assert state.reserved == 8 * MiB
    lease.release_hold_from_any_thread()
    lease.release_hold_from_any_thread()
    assert await _wait_until(lambda: state.active == 0 and state.reserved == 0)


def test_metadata_oversize_is_rejected_before_payload_load(client, admin, monkeypatch):
    files = _compact_files(1, 1)
    uuid = "60000000-0000-4000-8000-000000000003"
    base = _compact_payload(1, 1, 1, uuid, files)
    padding = "x" * (8 * MiB + 64 * 1024 - len(base.encode("utf-8")))
    oversized_name = "恢复预演库" + padding

    async def seed():
        return await _seed_manifest(
            client,
            files,
            size_override=100,
            uuid=uuid,
            library_name=oversized_name,
        )

    ids = client.portal.call(seed)
    assert ids["raw"] and len(ids["raw"]) > 8 * MiB
    params = _restore_params(ids)
    base = f"/api/library/libraries/{ids['library_id']}"

    async def forbidden(*args, **kwargs):
        raise AssertionError("oversized payload must not be loaded")

    monkeypatch.setattr(restore_preview, "_load_ledger_payload", forbidden)
    responses = [
        client.post(
            f"{base}/restore-preview",
            json=params,
            headers={"x-csrf-token": admin},
        ),
        client.get(f"{base}/restore-manifests/download", params=params),
        client.get(f"{base}/restore-preview/report", params=params),
    ]
    for response in responses:
        assert response.status_code == 413, response.text
        assert response.json()["detail"]["code"] == "manifest_too_large"


def test_api_1mib_manifest_preview_download_and_report(client, admin, monkeypatch):
    settings = _settings(
        restore_preview_cpu_concurrency=1,
        restore_preview_cpu_timeout=10.0,
        restore_preview_cpu_waiters=1,
        restore_preview_admission_concurrency=1,
        restore_preview_admission_waiters=1,
        restore_preview_admission_max_bytes=256 * MiB,
        restore_preview_admission_timeout=5.0,
        restore_preview_total_timeout=60.0,
    )
    monkeypatch.setattr(restore_preview, "get_settings", lambda: settings)
    files = _compact_files(1000, 5000)

    async def seed():
        return await _seed_manifest(client, files)

    ids = client.portal.call(seed)
    assert len(ids["raw"]) > MiB
    params = _restore_params(ids)
    base = f"/api/library/libraries/{ids['library_id']}"

    preview = client.post(
        f"{base}/restore-preview",
        json=params,
        headers={"x-csrf-token": admin},
    )
    assert preview.status_code == 200, preview.text
    body = preview.json()
    assert body["verification"]["computed_size"] == len(ids["raw"])
    assert body["verification"]["size_ok"] is True
    assert body["material"]["checksum_state"] == "verified"
    assert body["summary"]["entries"] == 1000
    del preview
    gc.collect()

    download = client.get(f"{base}/restore-manifests/download", params=params)
    assert download.status_code == 200, download.text
    assert download.content == ids["raw"]
    _assert_restore_download_headers(download)
    del download
    gc.collect()

    report = client.get(f"{base}/restore-preview/report", params=params)
    assert report.status_code == 200, report.text
    report_body = json.loads(report.content)
    assert report_body["material"]["checksum_state"] == "verified"
    assert "restore-report.json" in report.headers["content-disposition"]
    _assert_restore_download_headers(report)


def test_api_8mib_manifest_download_and_report(client, admin, monkeypatch):
    settings = _settings(
        restore_preview_cpu_concurrency=1,
        restore_preview_cpu_timeout=30.0,
        restore_preview_cpu_waiters=1,
        restore_preview_admission_concurrency=1,
        restore_preview_admission_waiters=1,
        restore_preview_admission_max_bytes=512 * MiB,
        restore_preview_admission_timeout=5.0,
        restore_preview_total_timeout=120.0,
    )
    monkeypatch.setattr(restore_preview, "get_settings", lambda: settings)
    files = _compact_files(2000, 10000)
    uuid = "60000000-0000-4000-8000-000000000004"
    base_payload = _compact_payload(1, 1, 1, uuid, files)
    padding = "x" * (8 * MiB - 64 * 1024 - len(base_payload.encode("utf-8")))
    library_name = "恢复预演库" + padding

    async def seed():
        return await _seed_manifest(
            client,
            files,
            uuid=uuid,
            library_name=library_name,
        )

    ids = client.portal.call(seed)
    assert 7 * MiB < len(ids["raw"]) <= 8 * MiB
    params = _restore_params(ids)
    base = f"/api/library/libraries/{ids['library_id']}"

    download = client.get(f"{base}/restore-manifests/download", params=params)
    assert download.status_code == 200, download.text
    assert download.content == ids["raw"]
    _assert_restore_download_headers(download)
    del download
    gc.collect()

    report = client.get(f"{base}/restore-preview/report", params=params)
    assert report.status_code == 200, report.text
    report_body = json.loads(report.content)
    assert report_body["verification"]["computed_size"] == len(ids["raw"])
    assert report_body["summary"]["entries"] == 2000
    assert len(report.content) > 1_000_000
    _assert_restore_download_headers(report)


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _start_restore_server(app):
    import uvicorn

    port = _free_port()
    server = uvicorn.Server(
        uvicorn.Config(
            app,
            host="127.0.0.1",
            port=port,
            log_level="warning",
            lifespan="on",
            http="httptools",
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.time() + 10
    while not server.started and time.time() < deadline:
        time.sleep(0.02)
    assert server.started, "uvicorn did not start"
    return server, thread, f"http://127.0.0.1:{port}"


def _stop_restore_server(server, thread):
    server.should_exit = True
    thread.join(timeout=10)


@pytest.fixture
def live_restore_app(tmp_path, monkeypatch):
    from app.config import Settings
    from app.main import create_app
    from starlette.responses import JSONResponse
    from starlette.routing import Route

    settings = Settings(
        data_dir=tmp_path,
        secret_key="socket-secret",
        restore_preview_cpu_concurrency=1,
        restore_preview_cpu_timeout=5.0,
        restore_preview_cpu_waiters=0,
        restore_preview_admission_concurrency=1,
        restore_preview_admission_waiters=0,
        restore_preview_admission_max_bytes=64 * MiB,
        restore_preview_admission_reserve_bytes=8 * MiB,
        restore_preview_admission_timeout=2.0,
        restore_preview_total_timeout=30.0,
        telegram_api_id=1000001,
        telegram_api_hash="0123456789abcdef0123456789abcdef",
    )
    app = create_app(settings)
    monkeypatch.setattr(restore_preview, "get_settings", lambda: settings)

    async def seed(request):
        files = [
            {
                "rel_path": "socket.mkv",
                "size": 10,
                "sha256": "2" * 64,
                "hash_provenance": "original_local_bound",
                "version_uuid": "00000000-0000-4000-8000-000000000001",
                "mime": "video/x-matroska",
                "part_count": 1,
                "parts": [
                    {
                        "idx": 0,
                        "offset": 0,
                        "length": 10,
                        "message_id": 9000000001,
                        "channel_id": 7001,
                        "document_id": 9000000002,
                        "document_dc_id": 2,
                        "document_size": 10,
                        "remote_account_id": 1,
                    }
                ],
            }
        ]
        async with request.app.state.db.write() as session:
            account = Account(phone="+10006603", status="online")
            session.add(account)
            await session.flush()
            library = Library(
                name="socket restore",
                account_id=account.id,
                channel_id=7001,
                root="/srv/socket-restore",
                verify_mode="sample",
            )
            session.add(library)
            await session.flush()
            job = LibraryJob(
                library_id=library.id,
                kind="upload",
                status="done",
                manifest_state="sent",
                manifest_generation=1,
                manifest_uuid="60000000-0000-4000-8000-000000000005",
                manifest_created_at=T1,
                manifest_payload="",
                manifest_sha256="",
                manifest_size=0,
            )
            session.add(job)
            await session.flush()
            payload = _payload(
                library.id,
                job.id,
                1,
                "60000000-0000-4000-8000-000000000005",
                T1.isoformat() + "Z",
                files,
            )
            raw = payload.encode("utf-8")
            row = LibraryManifestGeneration(
                job_id=job.id,
                generation=1,
                uuid="60000000-0000-4000-8000-000000000005",
                payload=payload,
                sha256=hashlib.sha256(raw).hexdigest(),
                size=len(raw),
                source_hash="f" * 64,
                manifest_created_at=T1,
                state="sent",
                message_id=5001,
                document_id=6001,
                peer_id=7001,
                document_dc_id=2,
                document_size=len(raw),
            )
            session.add(row)
            await session.flush()
            return JSONResponse(
                {
                    "library_id": int(library.id),
                    "job_id": int(job.id),
                    "generation_id": int(row.id),
                    "uuid": row.uuid,
                    "sha256": row.sha256,
                    "raw": len(raw),
                }
            )

    async def admission_state(request):
        state = restore_preview._admission_state(asyncio.get_running_loop())
        return JSONResponse(
            {
                "active": state.active,
                "waiters": state.waiters,
                "reserved": state.reserved,
            }
        )

    app.router.routes.append(Route("/__seed_restore", seed, methods=["POST"]))
    app.router.routes.append(
        Route("/__restore_admission_state", admission_state, methods=["POST"])
    )
    yield app


def test_real_socket_disconnect_keeps_lease_until_worker_finishes(
    live_restore_app, monkeypatch
):
    import httpx

    app = live_restore_app
    entered = threading.Event()
    release = threading.Event()
    original_verify = restore_preview._verify_manifest_bytes

    def slow_verify(material, library, job):
        entered.set()
        assert release.wait(10)
        return original_verify(material, library, job)

    monkeypatch.setattr(restore_preview, "_verify_manifest_bytes", slow_verify)
    server, thread, base = _start_restore_server(app)
    try:
        async def scenario():
            async with httpx.AsyncClient(timeout=15) as client:
                setup = await client.post(
                    f"{base}/api/auth/setup",
                    json={"username": "admin", "password": "supersecret123"},
                )
                assert setup.status_code == 200, setup.text
                seed = await client.post(f"{base}/__seed_restore")
                assert seed.status_code == 200, seed.text
                ids = seed.json()
                params = {
                    "source": "ledger",
                    "generation_id": ids["generation_id"],
                    "job_id": ids["job_id"],
                    "generation": 1,
                    "expected_uuid": ids["uuid"],
                    "expected_sha256": ids["sha256"],
                }
                url = f"{base}/api/library/libraries/{ids['library_id']}/restore-manifests/download"
                request_task = asyncio.create_task(client.get(url, params=params))
                assert await asyncio.to_thread(entered.wait, 5)
                state = (
                    await client.post(f"{base}/__restore_admission_state")
                ).json()
                assert state["active"] == 1
                assert state["reserved"] == 8 * MiB

                busy = await client.get(url, params=params)
                assert busy.status_code == 503, busy.text
                assert busy.headers.get("retry-after") == "5"
                assert busy.json()["detail"]["code"] == "preview_busy"

                request_task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await request_task
                state = (
                    await client.post(f"{base}/__restore_admission_state")
                ).json()
                assert state["active"] == 1
                assert state["reserved"] == 8 * MiB

                release.set()
                for _ in range(100):
                    state = (
                        await client.post(f"{base}/__restore_admission_state")
                    ).json()
                    if state["active"] == 0:
                        break
                    await asyncio.sleep(0.05)
                assert state["active"] == 0
                assert state["reserved"] == 0

        asyncio.run(scenario())
    finally:
        release.set()
        _stop_restore_server(server, thread)


def test_asgi_request_cancellation_keeps_lease_until_worker_finishes(
    client, admin, monkeypatch
):
    import httpx

    session_cookie = client.cookies.get("tgc_session")
    csrf_cookie = client.cookies.get("tgc_csrf")
    assert session_cookie and csrf_cookie
    monkeypatch.setattr(
        restore_preview,
        "get_settings",
        lambda: _settings(restore_preview_total_timeout=30.0),
    )
    entered = threading.Event()
    release = threading.Event()
    original_verify = restore_preview._verify_manifest_bytes

    def slow_verify(material, library, job):
        entered.set()
        assert release.wait(10)
        return original_verify(material, library, job)

    monkeypatch.setattr(restore_preview, "_verify_manifest_bytes", slow_verify)

    async def scenario():
        files = _compact_files(1, 1)
        ids = await _seed_manifest(
            client,
            files,
            uuid="60000000-0000-4000-8000-000000000006",
        )
        params = _restore_params(ids)
        url = (
            f"/api/library/libraries/{ids['library_id']}"
            "/restore-manifests/download"
        )
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            headers={
                "Cookie": f"tgc_session={session_cookie}; tgc_csrf={csrf_cookie}",
            },
        ) as async_client:
            request_task = asyncio.create_task(async_client.get(url, params=params))
            assert await asyncio.to_thread(entered.wait, 5)
            state = restore_preview._admission_state(asyncio.get_running_loop())
            assert state.active == 1
            assert state.reserved == 8 * MiB

            request_task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await request_task
            # Cancelling the ASGI handler returns the request promptly but the
            # detached worker still owns the admission lease until it finishes.
            assert state.active == 1
            assert state.reserved == 8 * MiB

            release.set()
            assert await _wait_until(
                lambda: state.active == 0 and state.reserved == 0
            )

    try:
        client.portal.call(scenario)
    finally:
        release.set()


def test_mixed_download_and_report_concurrently_with_two_admissions(
    client, admin, monkeypatch
):
    import httpx

    session_cookie = client.cookies.get("tgc_session")
    csrf_cookie = client.cookies.get("tgc_csrf")
    assert session_cookie and csrf_cookie
    monkeypatch.setattr(
        restore_preview,
        "get_settings",
        lambda: _settings(
            restore_preview_cpu_concurrency=2,
            restore_preview_cpu_waiters=0,
            restore_preview_admission_concurrency=2,
            restore_preview_admission_waiters=0,
            restore_preview_admission_max_bytes=32 * MiB,
            restore_preview_total_timeout=60.0,
        ),
    )

    async def scenario():
        files = _compact_files(50, 200)
        ids = await _seed_manifest(
            client,
            files,
            uuid="60000000-0000-4000-8000-000000000007",
        )
        params = _restore_params(ids)
        base = f"/api/library/libraries/{ids['library_id']}"
        transport = httpx.ASGITransport(app=client.app)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            headers={
                "Cookie": f"tgc_session={session_cookie}; tgc_csrf={csrf_cookie}",
            },
        ) as async_client:
            download, report = await asyncio.gather(
                async_client.get(f"{base}/restore-manifests/download", params=params),
                async_client.get(f"{base}/restore-preview/report", params=params),
            )
            assert download.status_code == 200, download.text
            assert report.status_code == 200, report.text
            assert download.content == ids["raw"]
            report_body = json.loads(report.content)
            assert report_body["verification"]["computed_size"] == len(ids["raw"])
            assert report_body["summary"]["entries"] == 50
            _assert_restore_download_headers(download)
            _assert_restore_download_headers(report)
            # httpx.ASGITransport keeps the raw ASGI body list on the
            # response stream even after Response.content is materialized.
            # Clear it so the test models a completed socket send and the
            # lease-bound body buffers can be freed.
            for response in (download, report):
                stream = getattr(response, "stream", None)
                inner = getattr(stream, "_stream", stream)
                body = getattr(inner, "_body", None)
                if isinstance(body, list):
                    body.clear()
            del response, stream, inner, body
            del download, report
            gc.collect()
            state = restore_preview._admission_state(asyncio.get_running_loop())
            assert await _wait_until(
                lambda: state.active == 0 and state.reserved == 0
            )

    client.portal.call(scenario)


def test_post_preview_holds_admission_lease_until_response_body_is_sent(
    client, admin, monkeypatch
):
    """The POST report body is lease-bound: the admission slot must stay held
    until the final ASGI response chunk has been handed to the server."""
    session_cookie = client.cookies.get("tgc_session")
    csrf_cookie = client.cookies.get("tgc_csrf")
    assert session_cookie and csrf_cookie
    monkeypatch.setattr(
        restore_preview,
        "get_settings",
        lambda: _settings(restore_preview_total_timeout=30.0),
    )

    async def scenario():
        files = _compact_files(1, 1)
        ids = await _seed_manifest(
            client,
            files,
            uuid="60000000-0000-4000-8000-000000000008",
        )
        body = json.dumps(_restore_params(ids)).encode("utf-8")
        path = f"/api/library/libraries/{ids['library_id']}/restore-preview"
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": path,
            "raw_path": path.encode("ascii"),
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", b"test"),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(body)).encode("ascii")),
                (
                    b"cookie",
                    f"tgc_session={session_cookie}; tgc_csrf={csrf_cookie}".encode(
                        "latin-1"
                    ),
                ),
                (b"x-csrf-token", csrf_cookie.encode("latin-1")),
            ],
            "client": ("127.0.0.1", 45678),
            "server": ("test", 80),
        }
        request_sent = False

        async def receive():
            nonlocal request_sent
            if not request_sent:
                request_sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            await asyncio.sleep(0.05)
            return {"type": "http.request", "body": b"", "more_body": False}

        body_started = asyncio.Event()
        send_release = asyncio.Event()
        status = None
        chunks: list[bytes] = []

        async def send(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            elif message["type"] == "http.response.body":
                chunks.append(message.get("body", b""))
                if message.get("more_body"):
                    return
                body_started.set()
                # Hold the final chunk inside send to model a slow client that
                # has not yet received the whole report body.
                await send_release.wait()

        task = asyncio.create_task(client.app(scope, receive, send))
        try:
            await asyncio.wait_for(body_started.wait(), timeout=5)
            state = restore_preview._admission_state(asyncio.get_running_loop())
            assert state.active == 1
            assert state.reserved == 8 * MiB
        finally:
            send_release.set()
        await task
        raw = b"".join(chunks)
        chunks.clear()
        assert status == 200
        report = json.loads(raw)
        assert report["report_version"] == 1
        assert report["summary"]["entries"] == 1
        del raw
        assert await _wait_until(lambda: state.active == 0 and state.reserved == 0)

    client.portal.call(scenario)
