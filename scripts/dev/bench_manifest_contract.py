#!/usr/bin/env python3
"""Synthetic manifest-contract and restore-preview benchmark.

The fixtures are generated locally (no network, no production database, no
Telegram calls).  Each size is validated by the Python reference, the optional
PyO3 wheel, the real Python audit, shadow mode, and a full read-only preview
route backed by an in-memory SQLite fixture.  Timings are process-local and
include only the measured call; database creation and fixture construction are
outside the timed sections.
"""

from __future__ import annotations

import argparse
import asyncio
import gc
import hashlib
import json
import math
import os
import platform
import resource
import statistics
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

# Make the benchmark runnable on a bare CI checkout (tests normally set these).
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="tgcopy-bench-"))
os.environ.setdefault("SECRET_KEY", "benchmark-only-secret")
os.environ.setdefault("TELEGRAM_API_ID", "1000001")
os.environ.setdefault("TELEGRAM_API_HASH", "0123456789abcdef0123456789abcdef")

from app.config import get_settings
from app.db.models import Account, Base, Library, LibraryJob
from app.db.session import Database
from app.library import importer, restore_preview
from app.library.cache import ChunkCache
from app.library.read_diagnostics import ReadDiagnostics
from app.library.stream import LibraryStreamer
from app.library.uploader import file_version
from app.library.webdav import WebDAVApp

try:
    from app.library import manifest_native
except ImportError:
    manifest_native = None
from app.library.manifest_contract import (
    CONTRACT_VERSION,
    EnvelopeExpected,
    strict_json_equal,
    validate_envelope,
)

ROOT = Path(__file__).resolve().parents[2]
LIMITS = {"max_bytes": 8 * 1024 * 1024, "max_files": 10_000, "max_parts": 50_000}
CREATED_AT = datetime(2026, 12, 21, 1, 2, 3)
MANIFEST_UUID = "60000000-0000-4000-8000-000000000001"
SHA256 = "a" * 64
ROUTE_ENDPOINTS = ("preview", "report", "raw")


def _git_commit() -> str:
    env = os.environ.get("GITHUB_SHA") or os.environ.get("GIT_COMMIT") or ""
    if env.strip():
        return env.strip()
    import subprocess

    try:
        return subprocess.check_output(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
    except Exception:
        return ""


def _cpu_model() -> str:
    try:
        for line in Path("/proc/cpuinfo").read_text(encoding="utf-8").splitlines():
            if line.startswith("model name"):
                return line.split(":", 1)[1].strip()
    except OSError:
        pass
    return platform.processor() or ""


def _expected_for(raw: bytes) -> EnvelopeExpected:
    return EnvelopeExpected(
        library_id=4,
        job_id=42,
        generation=1,
        manifest_uuid=MANIFEST_UUID,
        created_at=CREATED_AT,
        account_id=1,
        channel_id=9001,
        size=len(raw),
        sha256=hashlib.sha256(raw).hexdigest(),
    )


def _build_manifest(parts_count: int, files_count: int) -> bytes:
    """Build a valid manifest with unique message/document identities."""
    per_file, remainder = divmod(parts_count, files_count)
    files: list[dict] = []
    message_id = 100
    for file_index in range(files_count):
        count = per_file + (1 if file_index < remainder else 0)
        parts: list[dict] = []
        offset = 0
        for part_index in range(count):
            parts.append(
                {
                    "idx": part_index,
                    "offset": offset,
                    "length": 10,
                    "message_id": message_id,
                    "channel_id": 9001,
                    "document_id": message_id + 1,
                    "document_dc_id": 2,
                    "document_size": 10,
                    "remote_account_id": 1,
                }
            )
            offset += 10
            message_id += 1
        files.append(
            {
                "rel_path": f"Shows/{file_index:05d}/episode.mkv",
                "size": offset,
                "sha256": SHA256,
                "version_uuid": "11111111-2222-4333-8444-555555555555",
                "hash_provenance": "original_local_bound",
                "mime": "video/x-matroska",
                "parts": parts,
            }
        )
    manifest = {
        "format": "tgcopy-library-manifest/1",
        "library_id": 4,
        "job_id": 42,
        "manifest_uuid": MANIFEST_UUID,
        "generation": 1,
        "created_at": "2026-12-21T01:02:03Z",
        "files": files,
    }
    return json.dumps(manifest, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def _percentile_ms(ordered: list[float], fraction: float) -> float | None:
    """Nearest-rank percentile: ceil(p*n)-1, never a raw array index."""
    if not ordered:
        return None
    if fraction >= 0.95 and len(ordered) < 20:
        return None
    index = max(0, min(len(ordered) - 1, math.ceil(fraction * len(ordered)) - 1))
    return ordered[index]


def _latency_stats(samples: list[float]) -> dict:
    ordered = sorted(samples)
    if not ordered:
        return {
            "samples": 0,
            "method": "nearest-rank",
            "min_ms": None,
            "p50_ms": None,
            "p95_ms": None,
            "max_ms": None,
        }
    p50 = _percentile_ms(ordered, 0.50)
    p95 = _percentile_ms(ordered, 0.95)
    assert p50 is not None and p50 <= ordered[-1]
    if p95 is not None:
        assert p50 <= p95 <= ordered[-1]
    return {
        "samples": len(ordered),
        "method": "nearest-rank",
        "min_ms": round(ordered[0], 4),
        "p50_ms": round(p50, 4),
        "p95_ms": round(p95, 4) if p95 is not None else None,
        "max_ms": round(ordered[-1], 4),
    }


def _timed(call, iterations: int, warmup: int = 1) -> dict:
    for _ in range(warmup):
        call()
    samples: list[float] = []
    cpu_started = time.process_time()
    for _ in range(iterations):
        started = time.perf_counter_ns()
        call()
        samples.append((time.perf_counter_ns() - started) / 1_000_000)
    cpu = time.process_time() - cpu_started
    stats = _latency_stats(samples)
    stats.update(
        {
            "iterations": iterations,
            "warmup": warmup,
            "mean_ms": round(statistics.fmean(samples), 4),
            "cpu_seconds": round(cpu, 4),
        }
    )
    return stats


def _preview_core(raw: bytes, expected: EnvelopeExpected, verifier=validate_envelope):
    """Verify, parse, plan and classify without a database or response rows."""
    verification, data = verifier(raw, expected, **LIMITS)
    parsed = importer.parse_manifest(raw)
    plan = importer.plan_restore(
        parsed.files,
        [],
        duplicate_paths=parsed.duplicate_paths,
        tombstones=parsed.tombstones,
    ).as_dict()
    items, summary, invalid_items, duplicates = restore_preview._classify_items(
        parsed,
        plan,
        [],
        [],
        int(getattr(parsed, "duplicate_errors", 0) or 0),
        int(verification["raw_entries"]),
    )
    return verification, data, items, summary, invalid_items, duplicates


def _native_audit(raw: bytes, expected: EnvelopeExpected, native_result, reference=None):
    verification, data = native_result
    problems = restore_preview._audit_native_result(
        raw,
        expected,
        verification,
        data,
        max_files=LIMITS["max_files"],
        max_parts=LIMITS["max_parts"],
        reference=reference,
    )
    if problems:
        raise AssertionError(f"native audit failed: {problems}")
    return verification, data


def _seed_route_database(db: Database, raw: bytes, expected: EnvelopeExpected) -> None:
    async def seed() -> None:
        async with db.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with db.session_factory() as session:
            session.add(Account(id=1, phone="benchmark", status="online"))
            session.add(
                Library(
                    id=4,
                    name="benchmark",
                    account_id=1,
                    channel_id=9001,
                    channel_access_hash=0,
                    channel_title="benchmark",
                )
            )
            session.add(
                LibraryJob(
                    id=42,
                    library_id=4,
                    kind="upload",
                    status="done",
                    manifest_payload=raw.decode("utf-8"),
                    manifest_sha256=expected.sha256,
                    manifest_size=len(raw),
                    manifest_created_at=expected.created_at,
                    manifest_generation=1,
                    manifest_uuid=expected.manifest_uuid,
                    manifest_source_hash="",
                )
            )
            await session.commit()

    asyncio.run(seed())


def _route_identity(expected: EnvelopeExpected) -> restore_preview.MaterialIdentity:
    return restore_preview.MaterialIdentity(
        source="job_pointer",
        job_id=42,
        generation=1,
        expected_uuid=expected.manifest_uuid,
        expected_sha256=expected.sha256,
    )


def _bench_app(db: Database):
    from app.api import deps, routes_library
    from fastapi import FastAPI

    app = FastAPI()
    app.include_router(routes_library.router)

    @app.get("/healthz")
    async def healthz():
        return {"ok": True}

    app.dependency_overrides[deps.get_db] = lambda: db
    app.dependency_overrides[deps.current_user] = lambda: SimpleNamespace(id=1, username="benchmark")
    return app


async def _start_server(app):
    import uvicorn

    config = uvicorn.Config(
        app,
        host="127.0.0.1",
        port=0,
        log_level="warning",
        access_log=False,
        lifespan="off",
    )
    server = uvicorn.Server(config)
    task = asyncio.create_task(server.serve())
    while not server.started:
        if task.done():
            task.result()
        await asyncio.sleep(0.01)
    port = server.servers[0].sockets[0].getsockname()[1]
    return server, task, port


async def _stop_server(server, task) -> None:
    server.should_exit = True
    await task


async def _route_once(client, expected: EnvelopeExpected, endpoint: str = "preview") -> bytes:
    if endpoint == "preview":
        response = await client.post(
            "/api/library/libraries/4/restore-preview",
            json={
                "source": "job_pointer",
                "job_id": 42,
                "generation": 1,
                "expected_uuid": expected.manifest_uuid,
                "expected_sha256": expected.sha256,
            },
        )
    else:
        path = (
            "/api/library/libraries/4/restore-manifests/download"
            if endpoint == "raw"
            else "/api/library/libraries/4/restore-preview/report"
        )
        response = await client.get(
            path,
            params={
                "source": "job_pointer",
                "job_id": 42,
                "generation": 1,
                "expected_uuid": expected.manifest_uuid,
                "expected_sha256": expected.sha256,
            },
        )
    if response.status_code != 200:
        raise AssertionError(f"{endpoint} route returned {response.status_code}: {response.text[:200]}")
    return response.content


def _assert_route_payload(endpoint: str, value, expected: EnvelopeExpected) -> None:
    if endpoint in {"preview", "report"}:
        if not isinstance(value, bytes) or not value.startswith(b"{"):
            raise AssertionError(f"{endpoint} response is not JSON bytes")
        parsed = json.loads(value.decode("utf-8"))
        if parsed.get("report_version") != 1:
            raise AssertionError(f"{endpoint} response has an unexpected version")
        if endpoint == "preview" and parsed.get("result") not in {"clean", "review"}:
            raise AssertionError("preview response has an unexpected result")
    elif endpoint == "raw":
        if not isinstance(value, bytes) or len(value) != expected.size:
            raise AssertionError(
                "raw response is not byte-preserving: "
                f"size {len(value) if isinstance(value, bytes) else -1} != {expected.size}"
            )
        if hashlib.sha256(value).hexdigest() != expected.sha256:
            raise AssertionError("raw response sha256 does not match the manifest")
    else:
        raise ValueError(f"unknown route endpoint: {endpoint}")


async def _measure_route(
    db: Database,
    expected: EnvelopeExpected,
    iterations: int,
    *,
    concurrent: int = 1,
    endpoint: str = "preview",
) -> dict:
    import httpx

    stop = asyncio.Event()
    lag_samples: list[float] = []
    health_samples: list[float] = []
    cache_samples: list[float] = []

    async def heartbeat() -> None:
        while not stop.is_set():
            started = time.perf_counter()
            await asyncio.sleep(0.001)
            lag_samples.append(max(0.0, (time.perf_counter() - started - 0.001) * 1000))

    app = _bench_app(db)
    server, server_task, port = await _start_server(app)

    with tempfile.TemporaryDirectory(prefix="tgcopy-bench-probe-") as probe_dir:
        cache = ChunkCache(
            Path(probe_dir),
            max_bytes=8 * 1024 * 1024,
            chunk_bytes=64 * 1024,
        )
        chunk = b"x" * 4096
        cache_path = cache.path_for(1, "b" * 64, 0, 0)
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_bytes(chunk)

        # Exercise the real WebDAV GET path (not just the cache primitive)
        # against a synthetic one-part file whose chunk is already cached.
        # The streamer never contacts Telegram: a cache miss would need a
        # sender, while this probe must stay a cache-hit read.
        library = SimpleNamespace(
            id=1,
            account_id=1,
            channel_id=9001,
            channel_access_hash=0,
            name="benchmark",
        )
        file_row = SimpleNamespace(
            id=1,
            rel_path="cache.bin",
            name="cache.bin",
            size=len(chunk),
            mtime_ns=123456789,
            version_uuid="11111111-2222-4333-8444-555555555555",
            sha256="b" * 64,
            mime="application/octet-stream",
            uploaded_at=CREATED_AT,
            updated_at=CREATED_AT,
            created_at=CREATED_AT,
            parts_json=[
                {
                    "idx": 0,
                    "offset": 0,
                    "length": len(chunk),
                    "message_id": 100,
                    "channel_id": 9001,
                    "document_id": 101,
                    "document_size": len(chunk),
                    "remote_account_id": 1,
                }
            ],
        )
        version = file_version(len(chunk), file_row.mtime_ns)
        webdav_cache_path = cache.path_for(
            library.id,
            file_row.sha256,
            0,
            0,
            version=version,
            message_id=100,
            channel_id=9001,
            document_id="101",
            offset=0,
            part_length=len(chunk),
            account_id=1,
            channel_access_hash=0,
        )
        webdav_cache_path.parent.mkdir(parents=True, exist_ok=True)
        webdav_cache_path.write_bytes(chunk)
        runtime = SimpleNamespace(account_id=1, client=object(), sender=object())
        streamer = LibraryStreamer(
            db=None,
            runtimes={1: runtime},
            cache=cache,
            messages=None,
        )
        webdav_app = WebDAVApp(
            settings=SimpleNamespace(
                library_stream_concurrency=2,
                library_stream_slot_timeout=5.0,
            ),
            db=None,
            streamer=streamer,
            cache=cache,
            diagnostics=ReadDiagnostics(),
        )

        async def webdav_files(library_arg, rel):
            return [file_row]

        webdav_app._files = webdav_files

        async def webdav_send(message):
            return None

        async def webdav_receive():
            return {"type": "http.request", "body": b"", "more_body": False}

        webdav_scope = {
            "type": "http",
            "method": "GET",
            "headers": [],
            "asgi": {"spec_version": "2.4"},
        }

        client = httpx.AsyncClient(base_url=f"http://127.0.0.1:{port}", timeout=120.0)

        async def health_probe() -> None:
            while not stop.is_set():
                started = time.perf_counter()
                response = await client.get("/healthz")
                health_samples.append((time.perf_counter() - started) * 1000)
                if response.status_code != 200:
                    raise AssertionError(f"healthz returned {response.status_code}")
                await asyncio.sleep(0.002)

        async def cache_range_probe() -> None:
            while not stop.is_set():
                started = time.perf_counter()
                await webdav_app._get(
                    webdav_scope,
                    webdav_receive,
                    webdav_send,
                    library,
                    file_row.rel_path,
                    head=False,
                )
                cache_samples.append((time.perf_counter() - started) * 1000)
                await asyncio.sleep(0.002)

        tasks = [
            asyncio.create_task(heartbeat()),
            asyncio.create_task(health_probe()),
            asyncio.create_task(cache_range_probe()),
        ]
        per_call: list[float] = []
        batch_samples: list[float] = []
        cpu_started = time.process_time()
        try:
            await asyncio.sleep(0)
            for _ in range(iterations):
                started = time.perf_counter_ns()

                async def timed_call():
                    call_started = time.perf_counter_ns()
                    value = await _route_once(client, expected, endpoint)
                    per_call.append((time.perf_counter_ns() - call_started) / 1_000_000)
                    return value

                if concurrent > 1:
                    values = await asyncio.gather(*(timed_call() for _ in range(concurrent)))
                else:
                    values = [await timed_call()]
                batch_samples.append((time.perf_counter_ns() - started) / 1_000_000)
                for value in values:
                    _assert_route_payload(endpoint, value, expected)
                del values
        finally:
            stop.set()
            await asyncio.gather(*tasks)
            await client.aclose()
            await _stop_server(server, server_task)
    cpu = time.process_time() - cpu_started
    route = _latency_stats(per_call)
    route.update(
        {
            "endpoint": endpoint,
            "iterations": iterations,
            "requests": len(per_call),
            "concurrency": concurrent,
            "cpu_seconds": round(cpu, 4),
            "batch_ms": _latency_stats(batch_samples),
            "sample_unit": "per-request wall clock ms",
            "method": "nearest-rank",
            "transport": "http-over-tcp-127.0.0.1",
        }
    )
    route["event_loop"] = {
        "method": "nearest-rank",
        **_latency_stats(lag_samples),
        "note": "1 ms sleep heartbeat; p95 requires >=20 samples",
    }
    route["healthz_probe"] = _latency_stats(health_samples)
    route["webdav_cache_hit_range_probe"] = _latency_stats(cache_samples)
    return route


def _route_plan(target_bytes: int, endpoint: str, concurrent: int, iterations: int) -> int:
    """Bounded sample plan: >=20 samples wherever p95 is reported, fewer for 8 MiB."""
    large = target_bytes > 2 * 1024 * 1024
    if endpoint == "preview":
        if concurrent > 1:
            return 10 if large else max(20, 2)
        return 20 if large else max(20, iterations)
    if large:
        return 3 if concurrent > 1 else 5
    return 10 if concurrent > 1 else max(20, iterations)


def _run_route_matrix(db: Database, expected: EnvelopeExpected, target: int, iterations: int, engine: str) -> dict:
    timings: dict = {}
    for endpoint in ROUTE_ENDPOINTS:
        for concurrency in (1, 2):
            count = _route_plan(target, endpoint, concurrency, iterations)
            suffix = "" if endpoint == "preview" else f"_{endpoint}"
            if concurrency > 1:
                suffix += "_concurrent_2"
            timings[f"route_{engine}{suffix}"] = asyncio.run(
                _measure_route(db, expected, count, concurrent=concurrency, endpoint=endpoint)
            )
    return timings


async def _measure_admission_cases(db: Database, expected: EnvelopeExpected) -> dict:
    """Deterministic cancel and overload cases; not a load test."""
    settings = get_settings()
    identity = _route_identity(expected)
    cases: dict = {}

    async def _cancel_once() -> tuple[bool, float, int, int]:
        async with db.session_factory() as session:
            task = asyncio.create_task(restore_preview.preview_manifest(session, 4, identity))
            state = restore_preview._admission_state(asyncio.get_running_loop())
            wait_started = time.perf_counter()
            while state.active == 0 and time.perf_counter() - wait_started < 10:
                await asyncio.sleep(0.005)
            active_at_cancel = state.active
            reserved_at_cancel = state.reserved
            started = time.perf_counter_ns()
            task.cancel()
            cancelled = False
            try:
                await task
            except asyncio.CancelledError:
                cancelled = True
            return (
                cancelled,
                (time.perf_counter_ns() - started) / 1_000_000,
                active_at_cancel,
                reserved_at_cancel,
            )

    cancelled, cancel_ms, active_at_cancel, reserved_at_cancel = await _cancel_once()
    state = restore_preview._admission_state(asyncio.get_running_loop())
    drain_started = time.perf_counter()
    while state.active > 0 and time.perf_counter() - drain_started < 30:
        await asyncio.sleep(0.01)
    cases["cancel"] = {
        "cancelled": cancelled,
        "phase": "awaiter cancelled after the admission slot was taken",
        "active_at_cancel": active_at_cancel,
        "reserved_at_cancel": reserved_at_cancel,
        "cancel_to_exit_ms": round(cancel_ms, 4),
        "worker_drain_ms": round((time.perf_counter() - drain_started) * 1000, 4),
        "active_after_drain": state.active,
        "reserved_after_drain": state.reserved,
        "note": "awaiter cancels; the owned worker keeps the admission lease until it exits",
    }

    previous = {
        "restore_preview_admission_concurrency": settings.restore_preview_admission_concurrency,
        "restore_preview_admission_waiters": settings.restore_preview_admission_waiters,
        "restore_preview_admission_timeout": settings.restore_preview_admission_timeout,
    }
    try:
        settings.restore_preview_admission_concurrency = 1
        settings.restore_preview_admission_waiters = 0
        settings.restore_preview_admission_timeout = 0.05
        async with restore_preview._preview_admission():
            started = time.perf_counter_ns()
            error = None
            try:
                async with db.session_factory() as session:
                    await restore_preview.preview_manifest(session, 4, identity)
            except restore_preview.RestorePreviewError as exc:
                error = exc
            overload_ms = (time.perf_counter_ns() - started) / 1_000_000
        cases["overload"] = {
            "status_code": getattr(error, "status_code", None),
            "code": (getattr(error, "detail", None) or {}).get("code") if error else None,
            "retry_after": getattr(error, "retry_after", None),
            "latency_ms": round(overload_ms, 4),
            "note": "one admission slot held by a synthetic holder; a second preview must fail fast with 503 preview_busy",
        }
    finally:
        for key, value in previous.items():
            setattr(settings, key, value)
    return cases


def _current_rss_kib() -> int:
    try:
        for line in Path("/proc/self/status").read_text(encoding="utf-8").splitlines():
            if line.startswith("VmRSS:"):
                return int(line.split()[1])
    except OSError:
        pass
    return int(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss)


def _set_engine(engine: str) -> None:
    os.environ["RESTORE_MANIFEST_ENGINE"] = engine
    get_settings.cache_clear()


def _fixture_plan(target_bytes: int) -> tuple[int, int, int]:
    if target_bytes <= 16 * 1024:
        parts, files, iterations = 60, 6, 20
    elif target_bytes <= 2 * 1024 * 1024:
        parts, files, iterations = 6000, 600, 20
    else:
        parts, files, iterations = 47600, 4760, 10
    return parts, files, iterations


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--iterations", type=int, default=0, help="override per-size iterations")
    parser.add_argument("--out", type=Path)
    parser.add_argument("--require-native", action="store_true")
    parser.add_argument("--skip-route", action="store_true")
    parser.add_argument("--sizes", default="10240,1048576,8388608")
    args = parser.parse_args()
    targets = [int(value) for value in args.sizes.split(",") if value.strip()]

    native_available = manifest_native is not None
    try:
        native_info = manifest_native.native_info() if manifest_native is not None else {"available": False}
    except Exception as exc:  # optional wheel / broken installation
        native_available = False
        native_info = {"available": False, "error": type(exc).__name__}
    if args.require_native and not native_available:
        print("native wheel is required but unavailable", file=sys.stderr)
        return 2

    from app import __version__ as app_version

    results: dict = {
        "artifact": "bench-manifest-067",
        "generated_at": datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "commit": _git_commit(),
        "app_version": app_version,
        "cpu_model": _cpu_model(),
        "env": {
            "GITHUB_ACTIONS": os.environ.get("GITHUB_ACTIONS", ""),
            "GITHUB_RUN_ID": os.environ.get("GITHUB_RUN_ID", ""),
            "GITHUB_WORKFLOW": os.environ.get("GITHUB_WORKFLOW", ""),
            "ImageOS": os.environ.get("ImageOS", ""),
            "RUNNER_OS": os.environ.get("RUNNER_OS", ""),
            "RUNNER_ARCH": os.environ.get("RUNNER_ARCH", ""),
        },
        "fixture": "synthetic_manifest_sizes",
        "contract_version": CONTRACT_VERSION,
        "python": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "python_build": list(platform.python_build()),
        "platform": platform.platform(),
        "os": platform.system(),
        "os_release": platform.release(),
        "machine": platform.machine(),
        "cpu_count": os.cpu_count(),
        "runner": os.environ.get("GITHUB_ACTIONS", "") == "true" and "github-actions" or "local",
        "limits": LIMITS,
        "native": {"available": native_available, "info": native_info},
        "sizes": [],
        "notes": [
            "All inputs are synthetic manifests generated in memory; no Telegram, production database, or network is used.",
            "CPU and peak RSS are process-local; ru_maxrss is a high-water mark, not a per-call incremental RSS.",
            "Route timings include the read-only preview service, SQLite fixture queries and report construction.",
            "Rust pure core is measured through the PyO3 binding; the binding itself does not run the Python audit.",
            "Native timings are omitted when the optional wheel is unavailable.",
            "Route timings are measured over a real HTTP socket (uvicorn on 127.0.0.1, httpx client) and cover preview, raw manifest download and report endpoints.",
            "Per-request wall clock and batch wall clock are recorded separately; concurrency N means N overlapping requests per batch, each with its own connection.",
            "p50 is reported only with >=5 samples and p95 only with >=20 samples (nearest-rank); warmup runs are excluded; no sample is ever discarded.",
            "8 MiB uses a reduced sample plan (20 preview samples at concurrency 1, 10 batches at concurrency 2, 5/3 for raw and report) to stay inside the CI budget.",
            "The admission cancel/overload cases are deterministic service-level probes, not a load test.",
        ],
        "method": {
            "percentile": "nearest-rank",
            "min_samples": {"p50": 5, "p95": 20},
            "warmup": "excluded",
            "clock": "perf_counter_ns",
            "route_transport": "http-over-tcp-127.0.0.1",
            "heavy_bench": "CI only; never run on the production VPS",
        },
    }

    for target in targets:
        parts, files, default_iterations = _fixture_plan(target)
        iterations = args.iterations or default_iterations
        raw = _build_manifest(parts, files)
        if len(raw) > LIMITS["max_bytes"]:
            raise RuntimeError(f"generated manifest is too large: {len(raw)}")
        expected = _expected_for(raw)
        python_reference, python_data = validate_envelope(raw, expected, **LIMITS)
        if len(raw) != expected.size or hashlib.sha256(raw).hexdigest() != expected.sha256:
            raise AssertionError("fixture digest mismatch")
        size_result: dict = {
            "target_bytes": target,
            "raw_bytes": len(raw),
            "payload_sha256": expected.sha256,
            "payload_scope": {
                "library_id": 4,
                "job_id": 42,
                "generation": 1,
                "manifest_uuid": MANIFEST_UUID,
                "created_at": "2026-12-21T01:02:03Z",
            },
            "files": files,
            "parts": parts,
            "iterations": iterations,
            "timings": {
                "python_reference": _timed(
                    lambda raw=raw, expected=expected: validate_envelope(raw, expected, **LIMITS), iterations
                ),
                "importer_parse_manifest": _timed(
                    lambda raw=raw: importer.parse_manifest(raw), max(1, iterations // 2)
                ),
                "preview_core_python": _timed(
                    lambda raw=raw, expected=expected: _preview_core(raw, expected), iterations
                ),
            },
            "native": {"available": native_available},
        }

        if native_available:
            native_result = manifest_native.validate_envelope(raw, expected, **LIMITS)
            native_verification, native_data = native_result
            if not strict_json_equal(native_verification, python_reference) or not strict_json_equal(
                native_data, python_data
            ):
                raise AssertionError("native result differs from Python reference")

            def native_audit_call(raw=raw, expected=expected):
                return _native_audit(raw, expected, manifest_native.validate_envelope(raw, expected, **LIMITS))

            def shadow_call(raw=raw, expected=expected):
                ref = validate_envelope(raw, expected, **LIMITS)
                nv, nd = manifest_native.validate_envelope(raw, expected, **LIMITS)
                _native_audit(raw, expected, (nv, nd), reference=ref)
                compared, mismatches = restore_preview._shadow_mismatches(ref[0], ref[1], nv, nd)
                if mismatches:
                    raise AssertionError(f"shadow mismatch: {mismatches}")
                return compared

            size_result["native"] = {
                "available": True,
                "timings": {
                    "native_binding": _timed(
                        lambda raw=raw, expected=expected: manifest_native.validate_envelope(raw, expected, **LIMITS),
                        iterations,
                    ),
                    "native_plus_python_audit": _timed(native_audit_call, iterations),
                    "shadow": _timed(shadow_call, iterations),
                },
            }
            _set_engine("rust")
            size_result["timings"]["preview_core_rust"] = _timed(
                lambda raw=raw, expected=expected: _preview_core(
                    raw, expected, verifier=manifest_native.validate_envelope
                ),
                iterations,
            )
            if not args.skip_route:
                with tempfile.TemporaryDirectory(prefix="tgcopy-bench-route-") as directory:
                    db = Database(f"sqlite+aiosqlite:///{Path(directory) / 'route.db'}")
                    try:
                        _seed_route_database(db, raw, expected)
                        size_result["timings"].update(_run_route_matrix(db, expected, target, iterations, "rust"))
                        if target <= 1024 * 1024 and "admission_cases" not in results:
                            results["admission_cases"] = asyncio.run(_measure_admission_cases(db, expected))
                    finally:
                        asyncio.run(db.close())
        else:
            _set_engine("python")

        if not args.skip_route:
            _set_engine("python")
            with tempfile.TemporaryDirectory(prefix="tgcopy-bench-route-") as directory:
                db = Database(f"sqlite+aiosqlite:///{Path(directory) / 'route.db'}")
                try:
                    _seed_route_database(db, raw, expected)
                    size_result["timings"].update(_run_route_matrix(db, expected, target, iterations, "python"))
                    if target <= 1024 * 1024 and "admission_cases" not in results:
                        results["admission_cases"] = asyncio.run(_measure_admission_cases(db, expected))
                finally:
                    asyncio.run(db.close())

        gc.collect()
        rss_baseline = _current_rss_kib()
        rss_peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
        size_result["rss"] = {
            "method": "process high-water mark (ru_maxrss) + current VmRSS",
            "baseline_kib": rss_baseline,
            "peak_kib": rss_peak,
            "delta_kib": max(0, rss_peak - rss_baseline),
            "note": "peak is a process high-water mark; delta is not a per-call incremental RSS",
        }
        size_result["rss_kib"] = rss_peak
        results["sizes"].append(size_result)

    results["pid"] = os.getpid()
    rendered = json.dumps(results, indent=2, ensure_ascii=False)
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
