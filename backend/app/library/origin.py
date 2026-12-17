"""Strict, bounded parsing of producer completion claims and their origin.

The qB handoff marker is the only producer-owned identity for a download.
Amane may carry that identity forward inside its own bundle marker, but it
remains a nested ``origin`` object: it never turns the Amane marker into a qB
handoff, and it never authorises cleanup.  An Amane bundle observed without a
qB origin can still prove its own, separate identity.  Every field that later
reaches the UI is validated here first; malformed claims degrade to
"unknown" instead of raising or guessing from names or timestamps.
"""
from __future__ import annotations

import json
import math
import os
import re
import stat
from pathlib import Path
from typing import Any

HASH_RE = re.compile(r"^[0-9a-fA-F]{40}$")
MAX_MARKER_BYTES = 64 * 1024
MAX_ORIGIN_FILES = 128
MAX_NAME_LENGTH = 255
MAX_TOTAL_FILES = 10000
MAX_TIME = 4_102_444_800  # 2100-01-01, rejects overflow and absurd timestamps
MAX_BYTES = (1 << 63) - 1
MAX_DEV = (1 << 64) - 1
MAX_NS = MAX_TIME * 1_000_000_000


def _is_int(value: Any) -> bool:
    return type(value) is int


def _int(value: Any, *, minimum: int, maximum: int) -> int | None:
    if not _is_int(value) or value < minimum or value > maximum:
        return None
    return int(value)


def _number(value: Any, *, maximum: float = MAX_TIME) -> float | None:
    if type(value) not in (int, float):
        return None
    try:
        number = float(value)
    except (OverflowError, ValueError):
        return None
    if not math.isfinite(number) or number <= 0 or number > maximum:
        return None
    return number


def _safe_rel(value: Any) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 1024:
        return None
    if value.startswith("/") or "\\" in value or "\x00" in value:
        return None
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return value


def _file_entry(entry: Any, *, require_dev: bool) -> dict[str, Any] | None:
    if not isinstance(entry, dict):
        return None
    rel = _safe_rel(entry.get("path"))
    size = _int(entry.get("size"), minimum=0, maximum=MAX_BYTES)
    mtime_ns = _int(entry.get("mtime_ns"), minimum=0, maximum=MAX_NS)
    if rel is None or size is None or mtime_ns is None:
        return None
    out: dict[str, Any] = {"path": rel, "size": size, "mtime_ns": mtime_ns}
    dev = entry.get("dev")
    ino = entry.get("ino")
    if require_dev:
        dev = _int(dev, minimum=0, maximum=MAX_DEV)
        ino = _int(ino, minimum=0, maximum=MAX_DEV)
        if dev is None or ino is None:
            return None
        out["dev"] = dev
        out["ino"] = ino
    elif dev is not None or ino is not None:
        dev = _int(dev, minimum=0, maximum=MAX_DEV)
        ino = _int(ino, minimum=0, maximum=MAX_DEV)
        if dev is None or ino is None:
            return None
        out["dev"] = dev
        out["ino"] = ino
    return out


def _identity(entry: dict[str, Any]) -> tuple[int, int, int | None, int | None]:
    return (int(entry["size"]), int(entry["mtime_ns"]), entry.get("dev"), entry.get("ino"))


def _unique_entries(entries: list[dict[str, Any]]) -> bool:
    paths: set[str] = set()
    identities: set[tuple[int, int, int | None, int | None]] = set()
    for entry in entries:
        identity = _identity(entry)
        if entry["path"] in paths or identity in identities:
            return False
        paths.add(entry["path"])
        identities.add(identity)
    return True


def _relative_to(path: Path, root: Path | None) -> str | None:
    if root is None:
        return path.name
    try:
        root_r = root.resolve()
        path_r = path.resolve()
    except OSError:
        return None
    if path_r != root_r and root_r not in path_r.parents:
        return None
    try:
        return path_r.relative_to(root_r).as_posix()
    except ValueError:
        return None


def file_identity(path: Path, *, root: Path | None = None) -> dict[str, Any] | None:
    try:
        st = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        return None
    rel = _relative_to(path, root)
    if rel is None or _safe_rel(rel) is None:
        return None
    return {
        "path": rel,
        "size": int(st.st_size),
        "mtime_ns": int(st.st_mtime_ns),
        "dev": int(st.st_dev),
        "ino": int(st.st_ino),
    }


def _read_bounded_marker(marker: Path) -> dict[str, Any] | None:
    fd = -1
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(marker, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_MARKER_BYTES:
            return None
        chunks: list[bytes] = []
        remaining = MAX_MARKER_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, min(8192, remaining))
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw = b"".join(chunks)
        if len(raw) > MAX_MARKER_BYTES or len(raw) != st.st_size:
            return None
        payload = json.loads(raw.decode("utf-8", errors="replace"))
    except (OSError, ValueError, UnicodeError):
        return None
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
    return payload if isinstance(payload, dict) else None


def _read_claim_with_root(
    source_root: Path, path: Path
) -> tuple[dict[str, Any], Path] | None:
    try:
        root = source_root.resolve()
        current = path.resolve()
    except OSError:
        return None
    if current != root and root not in current.parents:
        return None
    candidates = [current.with_name(current.name + ".tgcopy-done")]
    parent = current.parent
    while True:
        candidates.append(parent / ".tgcopy-done")
        if parent == root:
            break
        if root not in parent.parents:
            return None
        parent = parent.parent
    for marker in candidates:
        marker_parent = marker.parent
        if marker_parent != root and root not in marker_parent.parents:
            continue
        payload = _read_bounded_marker(marker)
        if payload is not None:
            return payload, marker_parent
    return None


def read_completion_claim_with_root(
    source_root: Path, path: Path
) -> tuple[dict[str, Any], Path] | None:
    """Return the first bounded claim under ``source_root`` and its root."""
    return _read_claim_with_root(source_root, path)


def read_completion_claim(source_root: Path, path: Path) -> dict[str, Any] | None:
    found = _read_claim_with_root(source_root, path)
    return found[0] if found is not None else None


def _normalize_qb(
    raw: dict[str, Any], *, require_files: bool
) -> dict[str, Any] | None:
    torrent_hash = raw.get("torrent_hash")
    if not isinstance(torrent_hash, str) or not HASH_RE.fullmatch(torrent_hash):
        return None
    torrent_size = _int(raw.get("torrent_size"), minimum=1, maximum=MAX_BYTES)
    added_on = _int(raw.get("added_on"), minimum=1, maximum=MAX_TIME)
    completed_at = _int(raw.get("completed_at"), minimum=1, maximum=MAX_TIME)
    handoff_at = _number(raw.get("handoff_at", raw.get("at")))
    if (
        torrent_size is None
        or added_on is None
        or completed_at is None
        or handoff_at is None
        or added_on > completed_at
        or completed_at > int(handoff_at)
    ):
        return None

    files = raw.get("files")
    parsed_files: list[dict[str, Any]] = []
    if files is not None:
        if not isinstance(files, list) or not files or len(files) > MAX_ORIGIN_FILES:
            return None
        for entry in files:
            parsed = _file_entry(entry, require_dev=True)
            if parsed is None:
                return None
            parsed_files.append(parsed)
        if not _unique_entries(parsed_files):
            return None
    elif require_files:
        return None

    default_count = len(parsed_files)
    total_files = _int(
        raw.get("total_files", default_count), minimum=1, maximum=MAX_TOTAL_FILES
    )
    covered_files = _int(
        raw.get("covered_files", default_count), minimum=1, maximum=MAX_TOTAL_FILES
    )
    if (
        total_files is None
        or covered_files is None
        or covered_files > total_files
        or (parsed_files and covered_files > len(parsed_files))
    ):
        return None

    name = raw.get("torrent_name")
    if not isinstance(name, str):
        name = ""
    out: dict[str, Any] = {
        "kind": "qb-handoff",
        "torrent_hash": torrent_hash,
        "torrent_hash_short": torrent_hash[:12],
        "torrent_name": name[:MAX_NAME_LENGTH],
        "torrent_size": torrent_size,
        "added_on": added_on,
        "completed_at": completed_at,
        "handoff_at": float(handoff_at),
        "covered_files": covered_files,
        "total_files": total_files,
    }
    if parsed_files:
        out["files"] = parsed_files
    for key in (
        "amane_task_id",
        "amane_source_task_id",
        "amane_library_id",
        "amane_task_finished_at",
    ):
        value = raw.get(key)
        if value is not None:
            if key == "amane_task_finished_at":
                parsed = _number(value)
                if parsed is None:
                    return None
                out[key] = int(parsed)
            else:
                parsed_int = _int(value, minimum=1, maximum=MAX_BYTES)
                if parsed_int is None:
                    return None
                out[key] = parsed_int
    if (
        "amane_task_finished_at" in out
        and out["amane_task_finished_at"] < int(handoff_at)
    ):
        return None
    return out


def normalize_origin_payload(
    raw: Any,
    *,
    require_files: bool,
) -> dict[str, Any] | None:
    """Validate a qB origin object, with or without its file list.

    Marker-side callers additionally enforce the complete-marker counts in
    ``parse_origin_claim``; job rows carry aggregate coverage, which is allowed
    to be smaller than the marker's declared file list.
    """
    if not isinstance(raw, dict) or raw.get("kind") != "qb-handoff":
        return None
    return _normalize_qb(raw, require_files=require_files)


def normalize_amane_origin(raw: Any) -> dict[str, Any] | None:
    """Validate the job-stored identity of an Amane bundle without qB origin."""
    if not isinstance(raw, dict) or raw.get("kind") != "amane-bundle":
        return None
    task_id = _int(raw.get("amane_task_id"), minimum=1, maximum=MAX_BYTES)
    source_id = _int(raw.get("amane_source_task_id"), minimum=1, maximum=MAX_BYTES)
    library_id = _int(raw.get("amane_library_id"), minimum=1, maximum=MAX_BYTES)
    finished = _number(raw.get("amane_task_finished_at"))
    if task_id is None or source_id is None or library_id is None or finished is None:
        return None
    covered = _int(raw.get("covered_files"), minimum=1, maximum=MAX_TOTAL_FILES)
    total = _int(raw.get("total_files"), minimum=1, maximum=MAX_TOTAL_FILES)
    if covered is None or total is None or covered > total:
        return None
    out: dict[str, Any] = {
        "kind": "amane-bundle",
        "amane_task_id": task_id,
        "amane_source_task_id": source_id,
        "amane_library_id": library_id,
        "amane_task_finished_at": int(finished),
        "covered_files": covered,
        "total_files": total,
    }
    files = raw.get("files")
    if files is not None:
        if not isinstance(files, list) or len(files) > MAX_ORIGIN_FILES:
            return None
        parsed: list[dict[str, Any]] = []
        for entry in files:
            item = _file_entry(entry, require_dev=False)
            if item is None:
                return None
            parsed.append(item)
        if not _unique_entries(parsed):
            return None
        out["files"] = parsed
    return out


def _matches(entries: list[dict[str, Any]], current: dict[str, Any]) -> bool:
    for entry in entries:
        if entry["path"] != current["path"]:
            continue
        if entry["size"] != current["size"] or entry["mtime_ns"] != current["mtime_ns"]:
            continue
        if entry.get("dev") is not None and _identity(entry) != _identity(current):
            continue
        if entry.get("ino") is not None and _identity(entry) != _identity(current):
            continue
        return True
    return False


def _parse_aman_bundle(
    claim: dict[str, Any], current: dict[str, Any]
) -> tuple[dict[str, Any], list[dict[str, Any]]] | None:
    if claim.get("format") != "tgcopy-bundle/1" or claim.get("producer") != "amane":
        return None
    task_id = _int(claim.get("task_id"), minimum=1, maximum=MAX_BYTES)
    source_task_id = _int(claim.get("source_task_id"), minimum=1, maximum=MAX_BYTES)
    library_id = _int(claim.get("library_id"), minimum=1, maximum=MAX_BYTES)
    task_finished_at = _number(claim.get("task_finished_at"))
    if task_id is None or source_task_id is None or library_id is None or task_finished_at is None:
        return None
    top = claim.get("files")
    if not isinstance(top, list) or not top or len(top) > MAX_ORIGIN_FILES:
        return None
    top_files: list[dict[str, Any]] = []
    for entry in top:
        parsed = _file_entry(entry, require_dev=False)
        if parsed is None:
            return None
        top_files.append(parsed)
    if not _unique_entries(top_files) or not _matches(top_files, current):
        return None
    number = claim.get("number")
    if number is not None and (
        not isinstance(number, str) or not number or len(number) > MAX_NAME_LENGTH
    ):
        return None
    identity = {
        "amane_task_id": task_id,
        "amane_source_task_id": source_task_id,
        "amane_library_id": library_id,
        "amane_task_finished_at": int(task_finished_at),
    }
    return identity, top_files


def parse_origin_claim(
    claim: dict[str, Any] | None,
    path: Path,
    *,
    root: Path | None = None,
) -> dict[str, Any] | None:
    """Return a validated, bounded identity for *path*, or None.

    qB markers yield ``qb-handoff``.  Amane markers with a valid nested origin
    yield the same qB identity plus the Amane ids; an Amane marker without a
    nested origin yields a separate ``amane-bundle`` identity.  Nothing is
    guessed from release names or timestamps.
    """
    if not isinstance(claim, dict):
        return None
    current = file_identity(path, root=root)
    if current is None:
        return None

    if claim.get("kind") == "qb-handoff":
        origin = _normalize_qb(claim, require_files=True)
        if origin is None:
            return None
        files = origin.get("files") or []
        if (
            len(files) != origin["covered_files"]
            or len(files) != origin["total_files"]
            or not _matches(files, current)
        ):
            return None
        return origin

    parsed = _parse_aman_bundle(claim, current)
    if parsed is None:
        return None
    identity, top_files = parsed
    raw = claim.get("origin")
    if raw is None:
        return {
            "kind": "amane-bundle",
            **identity,
            "covered_files": 1,
            "total_files": len(top_files),
            "files": top_files,
        }
    if not isinstance(raw, dict):
        return None
    origin = _normalize_qb(raw, require_files=True)
    if origin is None:
        return None
    files = origin.get("files") or []
    if (
        len(files) != origin["covered_files"]
        or origin["total_files"] != len(top_files)
        or not _matches(files, current)
    ):
        return None
    if identity["amane_task_finished_at"] < int(origin["handoff_at"]):
        return None
    by_path = {entry["path"]: entry for entry in top_files}
    for entry in files:
        top_entry = by_path.get(entry["path"])
        if top_entry is None or top_entry["size"] != entry["size"] or top_entry["mtime_ns"] != entry["mtime_ns"]:
            return None
        for key in ("dev", "ino"):
            if top_entry.get(key) is not None and top_entry.get(key) != entry.get(key):
                return None
    origin.update(identity)
    return origin
