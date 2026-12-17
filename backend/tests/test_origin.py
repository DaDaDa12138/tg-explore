"""Strict origin claims: no short hashes, guesses, or stale file identities."""
from __future__ import annotations

import os
from pathlib import Path

from app.library.origin import (
    normalize_origin_payload,
    parse_origin_claim,
    read_completion_claim,
)


def _file(path: Path, data: bytes = b"video") -> dict:
    path.write_bytes(data)
    stat = os.stat(path)
    return {
        "path": path.name,
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "dev": stat.st_dev,
        "ino": stat.st_ino,
    }


def _qb_claim(file: dict) -> dict:
    return {
        "kind": "qb-handoff",
        "at": 1700000200.0,
        "torrent_hash": "a" * 40,
        "torrent_name": "Example",
        "torrent_size": file["size"],
        "added_on": 1700000000,
        "completed_at": 1700000100,
        "files": [file],
    }


def test_qb_origin_requires_current_file_identity_and_strict_values(tmp_path):
    video = tmp_path / "movie.mkv"
    identity = _file(video)
    claim = _qb_claim(identity)
    origin = parse_origin_claim(claim, video)
    assert origin is not None
    assert origin["torrent_hash"] == "a" * 40
    assert origin["torrent_hash_short"] == "a" * 12
    assert origin["covered_files"] == 1
    assert origin["total_files"] == 1

    for key, value in (
        ("torrent_hash", "a" * 16),
        ("torrent_hash", "g" * 40),
        ("added_on", 0),
        ("added_on", True),
        ("completed_at", 1700000300),
        ("handoff_at", float("inf")),
        ("handoff_at", float("nan")),
        ("torrent_size", 0),
    ):
        bad = dict(claim)
        bad[key] = value
        assert normalize_origin_payload(bad, require_files=True) is None, key

    bad = dict(claim)
    bad["files"] = [{**identity, "size": identity["size"] + 1}]
    assert parse_origin_claim(bad, video) is None

    legacy = dict(claim)
    legacy.pop("files")
    assert parse_origin_claim(legacy, video) is None

    video.write_bytes(b"changed")
    assert parse_origin_claim(claim, video) is None


def test_aman_origin_is_nested_and_verified_against_bundle(tmp_path):
    video = tmp_path / "video.mp4"
    identity = _file(video)
    origin = _qb_claim(identity)
    top_files = [{"path": identity["path"], "size": identity["size"], "mtime_ns": identity["mtime_ns"]}]
    claim = {
        "format": "tgcopy-bundle/1",
        "producer": "amane",
        "task_id": 52182,
        "source_task_id": 52176,
        "library_id": 1,
        "task_started_at": 1700000000,
        "task_finished_at": 1700000300,
        "files": top_files,
        "origin": origin,
    }
    parsed = parse_origin_claim(claim, video)
    assert parsed is not None
    assert parsed["kind"] == "qb-handoff"
    assert parsed["amane_task_id"] == 52182
    assert parsed["amane_source_task_id"] == 52176
    assert parsed["amane_library_id"] == 1

    early = dict(claim, task_finished_at=1700000100)
    assert parse_origin_claim(early, video) is None

    mismatch = dict(claim)
    mismatch["files"] = [{**top_files[0], "size": identity["size"] + 1}]
    assert parse_origin_claim(mismatch, video) is None

    missing_origin = {key: value for key, value in claim.items() if key != "origin"}
    independent = parse_origin_claim(missing_origin, video)
    assert independent is not None and independent["kind"] == "amane-bundle"


def test_origin_payload_rejects_bool_nan_overflow_and_bad_coverage(tmp_path):
    video = tmp_path / "movie.mkv"
    identity = _file(video)
    raw = _qb_claim(identity)
    raw["covered_files"] = 2
    raw["total_files"] = 1
    assert normalize_origin_payload(raw, require_files=True) is None

    raw = _qb_claim(identity)
    raw["total_files"] = 10_001
    raw["covered_files"] = 1
    assert normalize_origin_payload(raw, require_files=True) is None

    raw = _qb_claim(identity)
    raw["handoff_at"] = 1e30
    assert normalize_origin_payload(raw, require_files=True) is None

    raw = _qb_claim(identity)
    raw["amane_task_id"] = True
    assert normalize_origin_payload(raw, require_files=True) is None


def test_read_completion_claim_is_bounded_to_source_root(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    video = root / "movie.mkv"
    identity = _file(video)
    marker = root / "movie.mkv.tgcopy-done"
    marker.write_text(__import__("json").dumps(_qb_claim(identity)), encoding="utf-8")
    claim = read_completion_claim(root, video)
    assert claim is not None and claim["kind"] == "qb-handoff"

    outside = tmp_path / "outside"
    outside.mkdir()
    other = outside / "movie.mkv"
    other.write_bytes(b"x")
    assert read_completion_claim(root, other) is None


def test_origin_rejects_large_ints_path_change_and_marker_coverage_lies(tmp_path):
    video = tmp_path / "movie.mkv"
    identity = _file(video)
    claim = _qb_claim(identity)

    huge = dict(claim, added_on=10**400)
    assert normalize_origin_payload(huge, require_files=True) is None
    assert parse_origin_claim(huge, video) is None

    fake = dict(claim, covered_files=10, total_files=10)
    assert parse_origin_claim(fake, video) is None

    renamed = tmp_path / "different.mkv"
    video.rename(renamed)
    assert parse_origin_claim(claim, renamed) is None


def test_aman_bundle_without_qb_origin_keeps_independent_identity(tmp_path):
    video = tmp_path / "video.mp4"
    identity = _file(video)
    top_files = [
        {"path": identity["path"], "size": identity["size"], "mtime_ns": identity["mtime_ns"]}
    ]
    claim = {
        "format": "tgcopy-bundle/1",
        "producer": "amane",
        "task_id": 52182,
        "source_task_id": 52176,
        "library_id": 1,
        "task_finished_at": 1700000300,
        "files": top_files,
    }
    parsed = parse_origin_claim(claim, video)
    assert parsed is not None
    assert parsed["kind"] == "amane-bundle"
    assert parsed["amane_task_id"] == 52182
    assert parsed["amane_source_task_id"] == 52176
    assert parsed["amane_library_id"] == 1
    assert parsed["covered_files"] == 1 and parsed["total_files"] == 1

    huge = dict(claim, task_finished_at=10**400)
    assert parse_origin_claim(huge, video) is None
    duplicate = dict(claim, files=[top_files[0], top_files[0]])
    assert parse_origin_claim(duplicate, video) is None
    changed = dict(claim, files=[{**top_files[0], "size": identity["size"] + 1}])
    assert parse_origin_claim(changed, video) is None
