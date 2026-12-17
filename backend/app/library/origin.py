"""Strict, bounded parsing of producer completion claims and their origin.

The qB handoff marker is the only producer-owned identity for a download.
Amane may carry that identity forward inside its own bundle marker, but it
remains a nested ``origin`` object: it never turns the Amane marker into a qB
handoff, and it never authorises cleanup.  Every field that later reaches the
UI is validated here first; malformed claims degrade to "unknown" instead of
raising or guessing from names, short hashes, or timestamps.
"""
from __future__ import annotations

import json
import math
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


def _is_int(value: Any) -> bool:
    return type(value) is int


def _positive_int(value: Any, *, minimum: int = 1) -> bool:
    return _is_int(value) and value >= minimum


def _number(value: Any) -> float | None:
    if type(value) not in (int, float):
        return None
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        return None
    return number


def _safe_rel(value: Any) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 1024:
        return None
    if value.startswith("/") or "\\" in value:
        return None
    parts = value.split("/")
    if any(part in ("", ".", "..") for part in parts):
        return None
    return value


def _file_entry(entry: Any, *, require_dev: bool) -> dict[str, Any] | None:
    if not isinstance(entry, dict):
        return None
    rel = _safe_rel(entry.get("path"))
    size = entry.get("size")
    mtime_ns = entry.get("mtime_ns")
    if rel is None or not _positive_int(size, minimum=0) or not _positive_int(mtime_ns, minimum=0):
        return None
    out: dict[str, Any] = {"path": rel, "size": int(size), "mtime_ns": int(mtime_ns)}
    dev = entry.get("dev")
    ino = entry.get("ino")
    if require_dev:
        if not _positive_int(dev, minimum=0) or not _positive_int(ino, minimum=0):
            return None
        out["dev"] = int(dev)
        out["ino"] = int(ino)
    elif dev is not None or ino is not None:
        if not _positive_int(dev, minimum=0) or not _positive_int(ino, minimum=0):
            return None
        out["dev"] = int(dev)
        out["ino"] = int(ino)
    return out


def file_identity(path: Path) -> dict[str, Any] | None:
    try:
        st = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode):
        return None
    return {
        "path": path.name,
        "size": int(st.st_size),
        "mtime_ns": int(st.st_mtime_ns),
        "dev": int(st.st_dev),
        "ino": int(st.st_ino),
    }


def read_completion_claim(source_root: Path, path: Path) -> dict[str, Any] | None:
    """Read a bounded regular marker under ``source_root`` without symlinks."""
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
        try:
            st = marker.lstat()
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode) or stat.S_ISLNK(st.st_mode) or st.st_size > MAX_MARKER_BYTES:
            continue
        try:
            payload = json.loads(marker.read_text(encoding="utf-8", errors="replace"))
        except (OSError, ValueError):
            return None
        return payload if isinstance(payload, dict) else None
    return None


def normalize_origin_payload(
    raw: Any,
    *,
    require_files: bool,
    files_override: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Validate a qB origin object, with or without its file list."""
    if not isinstance(raw, dict) or raw.get("kind") != "qb-handoff":
        return None
    torrent_hash = raw.get("torrent_hash")
    if not isinstance(torrent_hash, str) or not HASH_RE.fullmatch(torrent_hash):
        return None
    torrent_size = raw.get("torrent_size")
    added_on = raw.get("added_on")
    completed_at = raw.get("completed_at")
    handoff_at = _number(raw.get("handoff_at", raw.get("at")))
    if (
        not _positive_int(torrent_size)
        or not _positive_int(added_on)
        or not _positive_int(completed_at)
        or added_on > MAX_TIME
        or completed_at > MAX_TIME
        or handoff_at is None
        or handoff_at > MAX_TIME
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
    elif require_files:
        return None
    if files_override is not None:
        parsed_files = files_override

    total_files = raw.get("total_files", len(parsed_files))
    covered_files = raw.get("covered_files", len(parsed_files))
    if (
        not _positive_int(total_files)
        or not _positive_int(covered_files)
        or covered_files > total_files
        or total_files > MAX_TOTAL_FILES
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
        "torrent_size": int(torrent_size),
        "added_on": int(added_on),
        "completed_at": int(completed_at),
        "handoff_at": float(handoff_at),
        "covered_files": int(covered_files),
        "total_files": int(total_files),
    }
    for key in (
        "amane_task_id",
        "amane_source_task_id",
        "amane_library_id",
        "amane_task_finished_at",
    ):
        value = raw.get(key)
        if value is not None:
            if not _positive_int(value):
                return None
            if key == "amane_task_finished_at" and value > MAX_TIME:
                return None
            out[key] = int(value)
    if (
        "amane_task_finished_at" in out
        and out["amane_task_finished_at"] < int(handoff_at)
    ):
        return None
    return out


def parse_origin_claim(
    claim: dict[str, Any] | None,
    path: Path,
) -> dict[str, Any] | None:
    """Return a validated, bounded origin for *path*, or None.

    Both qB handoff markers and Amane bundle markers are accepted.  Amane's
    nested origin is cross-checked against the bundle's own file list; a
    marker cannot invent a file that it did not declare.
    """
    if not isinstance(claim, dict):
        return None
    current = file_identity(path)
    if current is None:
        return None

    if claim.get("kind") == "qb-handoff":
        origin = normalize_origin_payload(claim, require_files=True)
        if origin is None:
            return None
        raw_files = claim.get("files")
        if not isinstance(raw_files, list) or not any(
            isinstance(entry, dict)
            and entry.get("size") == current["size"]
            and entry.get("mtime_ns") == current["mtime_ns"]
            and entry.get("dev") == current["dev"]
            and entry.get("ino") == current["ino"]
            for entry in raw_files
        ):
            return None
        return origin

    if claim.get("format") != "tgcopy-bundle/1" or claim.get("producer") != "amane":
        return None
    raw = claim.get("origin")
    if not isinstance(raw, dict):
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
    task_id = claim.get("task_id")
    source_task_id = claim.get("source_task_id")
    library_id = claim.get("library_id")
    task_finished_at = _number(claim.get("task_finished_at"))
    if (
        not _positive_int(task_id)
        or not _positive_int(source_task_id)
        or not _positive_int(library_id)
        or task_finished_at is None
    ):
        return None
    origin = normalize_origin_payload(raw, require_files=True)
    if origin is None:
        return None
    if task_finished_at < float(origin["handoff_at"]):
        return None
    raw_files = raw.get("files")
    if not isinstance(raw_files, list) or not any(
        isinstance(entry, dict)
        and entry.get("size") == current["size"]
        and entry.get("mtime_ns") == current["mtime_ns"]
        and entry.get("dev") == current["dev"]
        and entry.get("ino") == current["ino"]
        for entry in raw_files
    ):
        return None
    # The nested origin's file list must be a subset of the Amane bundle's
    # declared files; path/size/mtime must agree.  This prevents one marker
    # from attaching an unrelated qB identity to another bundle.
    by_path = {entry["path"]: entry for entry in top_files}
    for entry in raw_files:
        parsed = _file_entry(entry, require_dev=True)
        if parsed is None:
            return None
        top_entry = by_path.get(parsed["path"])
        if top_entry is None or top_entry["size"] != parsed["size"] or top_entry["mtime_ns"] != parsed["mtime_ns"]:
            return None
        if "dev" in top_entry and (top_entry["dev"] != parsed["dev"] or top_entry["ino"] != parsed["ino"]):
            return None
    origin.update(
        {
            "amane_task_id": int(task_id),
            "amane_source_task_id": int(source_task_id),
            "amane_library_id": int(library_id),
            "amane_task_finished_at": int(task_finished_at),
        }
    )
    return origin
