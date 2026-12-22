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
import os
import platform
import resource
import statistics
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path

# Make the benchmark runnable on a bare CI checkout (tests normally set these).
os.environ.setdefault("DATA_DIR", tempfile.mkdtemp(prefix="tgcopy-bench-"))
os.environ.setdefault("SECRET_KEY", "benchmark-only-secret")
os.environ.setdefault("TELEGRAM_API_ID", "1000001")
os.environ.setdefault("TELEGRAM_API_HASH", "0123456789abcdef0123456789abcdef")

from app.config import get_settings
from app.db.models import Account, Base, Library, LibraryJob
from app.db.session import Database
from app.library import importer, restore_preview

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
    ordered = sorted(samples)
    return {
        "iterations": iterations,
        "warmup": warmup,
        "min_ms": round(ordered[0], 4),
        "p50_ms": round(statistics.median(ordered), 4),
        "p95_ms": round(ordered[max(0, int(len(ordered) * 0.95) - 1)], 4),
        "max_ms": round(ordered[-1], 4),
        "mean_ms": round(statistics.fmean(ordered), 4),
        "cpu_seconds": round(cpu, 4),
    }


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


async def _route_once(db: Database, expected: EnvelopeExpected) -> dict:
    identity = restore_preview.MaterialIdentity(
        source="job_pointer",
        job_id=42,
        generation=1,
        expected_uuid=expected.manifest_uuid,
        expected_sha256=expected.sha256,
    )
    async with db.session_factory() as session:
        return await restore_preview.preview_manifest(session, 4, identity)


async def _measure_route(
    db: Database,
    expected: EnvelopeExpected,
    iterations: int,
    *,
    concurrent: int = 1,
) -> dict:
    lag_ms = 0.0
    stop = asyncio.Event()

    async def heartbeat() -> None:
        nonlocal lag_ms
        while not stop.is_set():
            started = time.perf_counter()
            await asyncio.sleep(0.001)
            lag_ms = max(lag_ms, (time.perf_counter() - started - 0.001) * 1000)

    task = asyncio.create_task(heartbeat())
    samples: list[float] = []
    cpu_started = time.process_time()
    try:
        for _ in range(iterations):
            started = time.perf_counter_ns()
            if concurrent > 1:
                await asyncio.gather(*(_route_once(db, expected) for _ in range(concurrent)))
            else:
                await _route_once(db, expected)
            samples.append((time.perf_counter_ns() - started) / 1_000_000)
    finally:
        stop.set()
        await task
    cpu = time.process_time() - cpu_started
    ordered = sorted(samples)
    return {
        "iterations": iterations,
        "concurrency": concurrent,
        "min_ms": round(ordered[0], 4),
        "p50_ms": round(statistics.median(ordered), 4),
        "p95_ms": round(ordered[max(0, int(len(ordered) * 0.95) - 1)], 4),
        "max_ms": round(ordered[-1], 4),
        "cpu_seconds": round(cpu, 4),
        "event_loop_max_lag_ms": round(lag_ms, 4),
    }


def _set_engine(engine: str) -> None:
    os.environ["RESTORE_MANIFEST_ENGINE"] = engine
    get_settings.cache_clear()


def _fixture_plan(target_bytes: int) -> tuple[int, int, int]:
    if target_bytes <= 16 * 1024:
        parts, files, iterations = 60, 6, 20
    elif target_bytes <= 2 * 1024 * 1024:
        parts, files, iterations = 6000, 600, 10
    else:
        parts, files, iterations = 47600, 4760, 3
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

    results: dict = {
        "fixture": "synthetic_manifest_sizes",
        "contract_version": CONTRACT_VERSION,
        "python": platform.python_version(),
        "platform": platform.platform(),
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
        ],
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
            "files": files,
            "parts": parts,
            "iterations": iterations,
            "timings": {
                "python_reference": _timed(lambda raw=raw, expected=expected: validate_envelope(raw, expected, **LIMITS), iterations),
                "importer_parse_manifest": _timed(lambda raw=raw: importer.parse_manifest(raw), max(1, iterations // 2)),
                "preview_core_python": _timed(lambda raw=raw, expected=expected: _preview_core(raw, expected), iterations),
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
                        size_result["timings"]["route_rust"] = asyncio.run(
                            _measure_route(db, expected, max(1, iterations // 2))
                        )
                        if target <= 1024 * 1024:
                            size_result["timings"]["route_rust_concurrent_2"] = asyncio.run(
                                _measure_route(db, expected, 2, concurrent=2)
                            )
                    finally:
                        asyncio.run(db.close())
        else:
            _set_engine("python")

        if not args.skip_route:
            with tempfile.TemporaryDirectory(prefix="tgcopy-bench-route-") as directory:
                db = Database(f"sqlite+aiosqlite:///{Path(directory) / 'route.db'}")
                try:
                    _seed_route_database(db, raw, expected)
                    size_result["timings"]["route_python"] = asyncio.run(
                        _measure_route(db, expected, max(1, iterations // 2))
                    )
                finally:
                    asyncio.run(db.close())

        gc.collect()
        size_result["rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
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
