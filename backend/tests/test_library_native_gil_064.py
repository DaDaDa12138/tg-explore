"""064: the real PyO3 wheel must release the GIL during pure Rust validation."""
from __future__ import annotations

import hashlib
import json
import threading
import time

import pytest

manifest_native = pytest.importorskip("tgcopy_manifest_native")


def _large_manifest() -> tuple[bytes, dict]:
    parts_count, files_count = 47_600, 4_760
    per_file, remainder = divmod(parts_count, files_count)
    files = []
    message_id = 100
    for file_index in range(files_count):
        count = per_file + (1 if file_index < remainder else 0)
        parts = []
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
                "sha256": "a" * 64,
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
        "manifest_uuid": "60000000-0000-4000-8000-000000000001",
        "generation": 1,
        "created_at": "2026-12-21T01:02:03Z",
        "files": files,
    }
    raw = json.dumps(manifest, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    expected = {
        "library_id": 4,
        "job_id": 42,
        "generation": 1,
        "manifest_uuid": "60000000-0000-4000-8000-000000000001",
        "created_at": "2026-12-21T01:02:03Z",
        "account_id": 1,
        "channel_id": 9001,
        "size": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    return raw, expected


def test_native_validation_releases_the_gil_for_other_python_threads():
    raw, expected = _large_manifest()
    limits = {"max_bytes": 8 * 1024 * 1024, "max_files": 10_000, "max_parts": 50_000}
    assert getattr(manifest_native, "GIL_RELEASED", False) is True

    # Warm up once so the first-call cost does not distort the heartbeat.
    first = manifest_native.validate_envelope(raw, expected, **limits)
    assert first["ok"] is True

    iterations = 5
    started = threading.Event()
    finished = threading.Event()
    failures: list[BaseException] = []

    def worker() -> None:
        try:
            started.set()
            for _ in range(iterations):
                result = manifest_native.validate_envelope(raw, expected, **limits)
                assert result["ok"] is True
        except BaseException as exc:  # pragma: no cover - assertion surface
            failures.append(exc)
        finally:
            finished.set()

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()
    started.wait(timeout=2)
    beats = 0
    started_at = time.perf_counter()
    while not finished.is_set() and time.perf_counter() - started_at < 10:
        beats += 1
        time.sleep(0.001)
    thread.join(timeout=5)
    assert not failures
    assert finished.is_set()
    # A GIL-holding native call would starve the heartbeat for the whole
    # validation. With detach(), it keeps ticking between the calls.
    assert beats > iterations * 3, f"heartbeat was starved: {beats} beats for {iterations} calls"
