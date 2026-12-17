#!/usr/bin/env python3
"""Turn a completed Amane ORGANIZE task into a tg-copy bundle claim.

Amane moves the video atomically, then writes NFO/poster/fanart/subtitles
directly at their final names. Its own task row reaches DONE only after that
handler returns, so the task completion is the producer event.

Ownership is not inferred from a unique time-window directory. The ORGANIZE
task must have exactly one DONE SCRAPE parent in the same root generation,
whose payload ``media_file_id`` is one of the ORGANIZE task's
``media_file_ids``. Amane's link key is normally ``organize:<media_file_id>``
(older/odd producers may use another suffix), so the key is not trusted as
identity by itself. Only directories whose name starts with the parent's
release ``number`` (and that were touched in the task window) are eligible. A
missing/ambiguous match is retried with bounded backoff, then recorded in the
persistent ``needs_review`` map instead of being silently dropped.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import math
import os
import re
import sqlite3
import stat
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

MARKER = ".tgcopy-done"
HASH_RE = re.compile(r"^[0-9a-fA-F]{40}$")
MAX_READY_ENTRIES = 64
MAX_READY_ROOTS = 16
MAX_READY_SECONDS = 2.0
MAX_ORIGIN_FILES = 64
MAX_MARKER_BYTES = 64 * 1024
VIDEO_EXT = {".mp4", ".mkv", ".avi", ".mov", ".m4v", ".webm", ".ts", ".m2ts", ".wmv", ".flv"}
SIDECAR_NAMES = {"poster.jpg", "thumb.jpg", "fanart.jpg", "folder.jpg", "banner.jpg"}
TEMP_SUFFIXES = (".part", ".tmp", ".crdownload", ".aria2", ".downloading", ".!qb")
RETRY_MAX = 10
RETRY_BASE = 60.0
RETRY_CAP = 3600.0

TASK_CTE = """
WITH organized AS (
    SELECT t.id, t.status, t.started_at, t.finished_at, t.payload, t.result,
           json_extract(t.payload, '$.library_id') AS library_id,
           l.video_template AS video_template,
           (
               SELECT COUNT(DISTINCT p.id)
               FROM task_links tl
               JOIN tasks p ON p.id = tl.parent_task_id
               WHERE tl.child_task_id = t.id
                 AND tl.key LIKE 'organize:%'
                 AND p.type = 'SCRAPE' AND p.status = 'DONE'
                 AND p.root_task_id IS NOT NULL
                 AND p.root_task_id = t.root_task_id
                 AND json_extract(p.payload, '$.media_file_id') IS NOT NULL
                 AND json_extract(p.payload, '$.media_file_id') IN (
                     SELECT value FROM json_each(t.payload, '$.media_file_ids')
                 )
           ) AS parent_candidates,
           (
               SELECT CASE WHEN COUNT(DISTINCT p.id) = 1 THEN MAX(p.id) END
               FROM task_links tl
               JOIN tasks p ON p.id = tl.parent_task_id
               WHERE tl.child_task_id = t.id
                 AND tl.key LIKE 'organize:%'
                 AND p.type = 'SCRAPE' AND p.status = 'DONE'
                 AND p.root_task_id IS NOT NULL
                 AND p.root_task_id = t.root_task_id
                 AND json_extract(p.payload, '$.media_file_id') IS NOT NULL
                 AND json_extract(p.payload, '$.media_file_id') IN (
                     SELECT value FROM json_each(t.payload, '$.media_file_ids')
                 )
           ) AS parent_id
    FROM tasks t
    JOIN libraries l ON l.id = json_extract(t.payload, '$.library_id')
    WHERE t.type = 'ORGANIZE' AND t.status = 'DONE'
)
SELECT o.*, p.type AS parent_type, p.status AS parent_status, p.payload AS parent_payload
FROM organized o
LEFT JOIN tasks p ON p.id = o.parent_id
"""


def parse_ts(value: str | None) -> float | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def read_state(path: Path) -> dict:
    try:
        data = json.loads(path.read_text())
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def write_json(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n")
    os.replace(tmp, path)


def is_temporary(name: str) -> bool:
    lower = name.lower()
    return lower.startswith(".") or lower.endswith(TEMP_SUFFIXES)


def bundle_members(root: Path) -> list[dict]:
    members: list[dict] = []
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        for name in sorted(files):
            if name == MARKER or is_temporary(name):
                continue
            path = Path(base) / name
            try:
                if not path.is_file() or path.is_symlink():
                    continue
                stat = path.stat()
            except OSError:
                continue
            members.append(
                {
                    "path": path.relative_to(root).as_posix(),
                    "size": int(stat.st_size),
                    "mtime_ns": int(stat.st_mtime_ns),
                    "dev": int(stat.st_dev),
                    "ino": int(stat.st_ino),
                }
            )
    return members


def looks_like_bundle(root: Path, names: set[str]) -> bool:
    if any(Path(name).suffix.lower() in VIDEO_EXT for name in names):
        return True
    if any(name.lower() in SIDECAR_NAMES for name in names):
        return True
    return any(name.lower().endswith(".nfo") for name in names)


def _touched_in_window(root: Path, files: list[str], start: float, end: float) -> bool:
    try:
        if start <= root.stat().st_mtime <= end:
            return True
    except OSError:
        return False
    for name in files:
        try:
            if start <= (root / name).stat().st_mtime <= end:
                return True
        except OSError:
            continue
    return False


def bundle_for_task(root: Path, number: str, start: float, end: float) -> list[Path]:
    """Return directories whose name and touch time identify this release.

    The number comes from the linked SCRAPE parent, not from a guess. Two
    same-number releases in different years remain ambiguous and are deferred.
    """
    needle = number.casefold()
    found: list[Path] = []
    for base, dirs, files in os.walk(root):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        path = Path(base)
        if path == root or path.is_symlink():
            continue
        name = path.name.casefold()
        if not (name == needle or name.startswith(needle + "-") or name.startswith(needle + " ")):
            continue
        names = set(files)
        if not looks_like_bundle(path, names):
            continue
        if not _touched_in_window(path, files, start, end):
            continue
        found.append(path)
    found.sort(key=lambda path: (len(path.parts), str(path)))
    kept: list[Path] = []
    for path in found:
        if any(path.is_relative_to(parent) for parent in kept):
            continue
        kept.append(path)
    return kept


def template_root(template: str | None) -> Path | None:
    """Return the static directory prefix of an Amane video template."""
    if not template:
        return None
    parts = Path(template).parts
    fixed: list[str] = []
    for part in parts:
        if "{" in part or "}" in part:
            break
        fixed.append(part)
    if not fixed:
        return None
    return Path(*fixed)


def _under_roots(path: Path, roots: list[Path]) -> bool:
    try:
        resolved = path.resolve()
    except OSError:
        return False
    return any(resolved != root and resolved.is_relative_to(root) for root in roots)


def _identity(path: Path) -> dict:
    stat = path.stat()
    return {"device": int(stat.st_dev), "inode": int(stat.st_ino)}


def _marker_identity_matches(marker: Path, bundle: Path) -> bool:
    """Reject a marker from an earlier directory that reused the same name."""
    try:
        payload = json.loads(marker.read_text())
        ident = payload.get("bundle_identity")
        if not isinstance(ident, dict):
            return False
        stat = bundle.stat()
        return int(ident.get("device", -1)) == int(stat.st_dev) and int(
            ident.get("inode", -1)
        ) == int(stat.st_ino)
    except (OSError, ValueError, TypeError):
        return False


def prune_bundle(bundle: Path, roots: list[Path]) -> bool:
    """Remove a marker and its now-empty bundle directory.

    A marker is renamed aside before rmdir, then restored if the directory is no
    longer empty. The marker must carry the bundle's device/inode identity, so a
    stale temp marker cannot authorize a recreated directory. Legacy markers
    without identity are left for a human instead of guessed.
    """
    if bundle.is_symlink() or not bundle.is_dir() or not _under_roots(bundle, roots):
        return False
    marker = bundle / MARKER
    if not marker.exists():
        stale = sorted(bundle.glob(f"{MARKER}.*.prune")) + sorted(
            bundle.parent.glob(f"{MARKER}.{bundle.name}.*.prune")
        )
        if len(stale) != 1 or stale[0].is_symlink() or not stale[0].is_file():
            return False
        if any(path != stale[0] for path in bundle.iterdir()):
            return False
        if not _marker_identity_matches(stale[0], bundle):
            return False
        try:
            os.replace(stale[0], marker)
        except OSError:
            return False
    if marker.is_symlink() or not marker.is_file():
        return False
    if not _marker_identity_matches(marker, bundle):
        return False
    for base, dirs, files in os.walk(bundle, followlinks=False):
        if Path(base).is_symlink():
            return False
        for name in dirs:
            if (Path(base) / name).is_symlink():
                return False
        for name in files:
            item = Path(base) / name
            if item != marker:
                return False
    temp = bundle.parent / f"{MARKER}.{bundle.name}.{os.getpid()}.prune"
    if temp.exists():
        return False
    try:
        os.replace(marker, temp)
        for base, _dirs, _files in os.walk(bundle, topdown=False):
            if base == str(bundle):
                continue
            try:
                Path(base).rmdir()
            except OSError:
                raise
        bundle.rmdir()
    except OSError:
        if temp.exists() and not marker.exists():
            try:
                os.replace(temp, marker)
            except OSError:
                pass
        return False
    try:
        temp.unlink()
    except OSError:
        pass
    return True


def parent_number(task: sqlite3.Row) -> str:
    if str(task["parent_type"] or "") != "SCRAPE" or str(task["parent_status"] or "") != "DONE":
        return ""
    try:
        payload = json.loads(task["parent_payload"] or "{}")
    except ValueError:
        return ""
    number = str(payload.get("number") or "").strip()
    if not number or "/" in number or "\\" in number or ".." in number:
        return ""
    return number


def _int(value: object, *, minimum: int = 0) -> int | None:
    if type(value) is not int or value < minimum:
        return None
    return value


def _read_ready_marker(marker: Path) -> dict | None:
    """Open one regular marker without following links and read it bounded."""
    fd = -1
    try:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        fd = os.open(marker, flags)
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_size > MAX_MARKER_BYTES:
            return None
        raw = b""
        while len(raw) <= MAX_MARKER_BYTES:
            chunk = os.read(fd, min(8192, MAX_MARKER_BYTES + 1 - len(raw)))
            if not chunk:
                break
            raw += chunk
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


def _load_ready_origins(ready_roots: list[Path]) -> tuple[list[dict], bool]:
    """Read bounded qB handoff markers from ready roots (never by name).

    ``complete`` is False as soon as a root, the entry budget, or the time
    budget is exhausted; callers must not claim a unique origin from a
    truncated scan.
    """
    origins: list[dict] = []
    complete = True
    deadline = time.monotonic() + MAX_READY_SECONDS
    seen = 0
    if len(ready_roots) > MAX_READY_ROOTS:
        complete = False
    for root in ready_roots[:MAX_READY_ROOTS]:
        try:
            iterator = os.scandir(root)
        except OSError:
            complete = False
            continue
        try:
            with iterator:
                for entry in iterator:
                    if seen >= MAX_READY_ENTRIES or time.monotonic() >= deadline:
                        complete = False
                        break
                    seen += 1
                    try:
                        if entry.is_dir(follow_symlinks=False):
                            marker = Path(entry.path) / MARKER
                        elif entry.is_file(follow_symlinks=False) and entry.name.endswith(".tgcopy-done"):
                            marker = Path(entry.path)
                        else:
                            continue
                    except OSError:
                        continue
                    payload = _read_ready_marker(marker)
                    if not isinstance(payload, dict) or payload.get("kind") != "qb-handoff":
                        continue
                    hash_value = payload.get("torrent_hash")
                    added_on = _int(payload.get("added_on"), minimum=1)
                    completed_at = _int(payload.get("completed_at"), minimum=1)
                    torrent_size = _int(payload.get("torrent_size"), minimum=1)
                    handoff_at = payload.get("at")
                    files = payload.get("files")
                    if (
                        not isinstance(hash_value, str)
                        or not HASH_RE.fullmatch(hash_value)
                        or added_on is None
                        or completed_at is None
                        or torrent_size is None
                        or added_on > 4_102_444_800
                        or completed_at > 4_102_444_800
                        or type(handoff_at) not in (int, float)
                        or not math.isfinite(float(handoff_at))
                        or not 0 < float(handoff_at) <= 4_102_444_800
                        or added_on > completed_at
                        or completed_at > int(handoff_at)
                        or not isinstance(files, list)
                        or not files
                        or len(files) > MAX_ORIGIN_FILES
                    ):
                        continue
                    if payload.get("covered_files", len(files)) != len(files) or payload.get("total_files", len(files)) != len(files):
                        continue
                    parsed_files = []
                    seen_paths: set[str] = set()
                    seen_ids: set[tuple[int, int, int, int]] = set()
                    for item in files:
                        if not isinstance(item, dict):
                            break
                        rel = item.get("path")
                        size = _int(item.get("size"), minimum=0)
                        mtime_ns = _int(item.get("mtime_ns"), minimum=0)
                        dev = _int(item.get("dev"), minimum=0)
                        ino = _int(item.get("ino"), minimum=0)
                        if (
                            not isinstance(rel, str)
                            or not rel
                            or rel.startswith("/")
                            or "\\" in rel
                            or ".." in rel.split("/")
                            or size is None
                            or mtime_ns is None
                            or dev is None
                            or ino is None
                            or mtime_ns > 4_102_444_800 * 1_000_000_000
                            or size > (1 << 63) - 1
                            or dev > (1 << 64) - 1
                            or ino > (1 << 64) - 1
                            or rel in seen_paths
                            or (size, mtime_ns, dev, ino) in seen_ids
                        ):
                            break
                        seen_paths.add(rel)
                        seen_ids.add((size, mtime_ns, dev, ino))
                        parsed_files.append(
                            {"path": rel, "size": size, "mtime_ns": mtime_ns, "dev": dev, "ino": ino}
                        )
                    if len(parsed_files) != len(files):
                        continue
                    name = payload.get("torrent_name")
                    origins.append(
                        {
                            "kind": "qb-handoff",
                            "torrent_hash": hash_value,
                            "torrent_name": name[:255] if isinstance(name, str) else "",
                            "torrent_size": torrent_size,
                            "added_on": added_on,
                            "completed_at": completed_at,
                            "handoff_at": float(handoff_at),
                            "files": parsed_files,
                        }
                    )
                    if len(origins) >= MAX_READY_ENTRIES:
                        complete = False
                        break
        finally:
            pass
    return origins, complete


def _origin_for_bundle(
    bundle: Path, members: list[dict], origins: list[dict], *, complete: bool = True
) -> dict | None:
    """Match a ready qB marker by file identity, never by release name."""
    if not complete or not members or not origins:
        return None
    seen_paths: set[str] = set()
    seen_ids: set[tuple[int, int, int, int]] = set()
    for member in members:
        ident = (member["size"], member["mtime_ns"], member["dev"], member["ino"])
        if member["path"] in seen_paths or ident in seen_ids:
            return None
        seen_paths.add(member["path"])
        seen_ids.add(ident)
    matches: list[tuple[dict, list[dict]]] = []
    for origin in origins:
        by_identity = {}
        for item in origin["files"]:
            ident = (item["size"], item["mtime_ns"], item["dev"], item["ino"])
            if ident in by_identity:
                return None
            by_identity[ident] = item
        matched = [
            member
            for member in members
            if (member["size"], member["mtime_ns"], member["dev"], member["ino"]) in by_identity
        ]
        if matched:
            matches.append((origin, matched))
    if len(matches) != 1:
        return None
    origin, matched = matches[0]
    return {
        "kind": "qb-handoff",
        "torrent_hash": origin["torrent_hash"],
        "torrent_name": origin["torrent_name"],
        "torrent_size": origin["torrent_size"],
        "added_on": origin["added_on"],
        "completed_at": origin["completed_at"],
        "handoff_at": origin["handoff_at"],
        "files": [
            {
                "path": member["path"],
                "size": member["size"],
                "mtime_ns": member["mtime_ns"],
                "dev": member["dev"],
                "ino": member["ino"],
            }
            for member in matched
        ],
        "covered_files": len(matched),
        "total_files": len(members),
    }


def marker_payload(task: sqlite3.Row, root: Path, *, origin: dict | None = None) -> dict:
    members = bundle_members(root)
    number = parent_number(task)
    return {
        "format": "tgcopy-bundle/1",
        "producer": "amane",
        "task_id": int(task["id"]),
        "source_task_id": int(task["parent_id"] or 0),
        "number": number,
        "library_id": int(task["library_id"]),
        "task_started_at": task["started_at"],
        "task_finished_at": task["finished_at"],
        "created_at": int(time.time()),
        "bundle_identity": _identity(root),
        "files": members,
        **({"origin": origin} if origin is not None else {}),
    }


def _review_entry(task: sqlite3.Row, reason: str, attempts: int, now: float) -> dict:
    return {
        "task": int(task["id"]),
        "reason": reason,
        "attempts": attempts,
        "last_seen": int(now),
        "number": parent_number(task),
        "library_id": int(task["library_id"]),
    }


def _defer_or_review(
    task: sqlite3.Row,
    reason: str,
    attempts: int,
    now: float,
    deferred: dict[int, dict],
    review: dict[str, dict],
    report: dict,
    extra: dict | None = None,
) -> None:
    task_id = int(task["id"])
    if attempts > RETRY_MAX:
        deferred.pop(task_id, None)
        entry = _review_entry(task, reason, attempts, now)
        if extra:
            entry.update(extra)
        review[str(task_id)] = entry
        report["needs_review"].append(entry)
        return
    item = {
        "attempts": attempts,
        "next_at": now + min(RETRY_CAP, RETRY_BASE * (2 ** (attempts - 1))),
    }
    if extra:
        item.update(extra)
    deferred[task_id] = item
    report["deferred"].append({"task": task_id, "reason": reason, "attempts": attempts, **extra})


def _attempts(task_id: int, deferred: dict[int, dict]) -> int:
    return int(deferred.get(task_id, {}).get("attempts") or 0) + 1


def fetch_tasks(
    conn: sqlite3.Connection,
    where: str,
    params: tuple,
    order: str,
    limit: int,
) -> list[sqlite3.Row]:
    sql = f"{TASK_CTE} WHERE {where} {order} LIMIT ?"
    return list(conn.execute(sql, (*params, max(1, limit))))


def run(args: argparse.Namespace) -> dict:
    db_path = Path(args.db)
    checkpoint = Path(args.checkpoint)
    state = read_state(checkpoint)
    last = int(state.get("last_task_id") or 0)
    now = time.time()
    deferred = {
        int(key): value
        for key, value in (state.get("deferred") or {}).items()
        if str(key).isdigit() and isinstance(value, dict)
    }
    review = {
        str(key): value
        for key, value in (state.get("needs_review") or {}).items()
        if str(key).isdigit() and isinstance(value, dict)
    }
    since = now - max(1, args.lookback_hours) * 3600
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        if last:
            rows = fetch_tasks(conn, "o.id > ?", (last,), "ORDER BY o.id", args.max_tasks)
        else:
            stamp = datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%d %H:%M:%S")
            rows = fetch_tasks(
                conn, "o.finished_at >= ?", (stamp,), "ORDER BY o.id DESC", args.max_tasks
            )
            rows.reverse()
        due = [task_id for task_id, info in deferred.items() if float(info.get("next_at") or 0) <= now][:20]
        if due:
            marks = ",".join("?" for _ in due)
            rows += fetch_tasks(conn, f"o.id IN ({marks})", tuple(due), "ORDER BY o.id", 50)
        library_rows = list(conn.execute("SELECT video_template, path FROM libraries"))
        roots = [
            root
            for root in (template_root(row["video_template"]) for row in library_rows)
            if root is not None
        ]
        roots = [root.resolve() for root in roots if root.is_dir()]
        ready_roots = [
            Path(row["path"]).expanduser().resolve()
            for row in library_rows
            if row["path"] and Path(row["path"]).expanduser().is_dir()
        ]
        ready_origins, ready_origins_complete = _load_ready_origins(ready_roots)
    finally:
        conn.close()
    report = {
        "scanned": 0,
        "marked": [],
        "skipped": [],
        "errors": [],
        "pruned": [],
        "deferred": [],
        "needs_review": [],
    }
    newest_seen = last
    tracked = [Path(item) for item in state.get("markers", []) if isinstance(item, str)]
    if args.prune:
        tracked.append(Path(args.prune) / MARKER)
    tracked = [marker for marker in tracked if _under_roots(marker.parent, roots)]
    seen_ids: set[int] = set()
    for task in rows:
        task_id = int(task["id"])
        if task_id in seen_ids:
            continue
        seen_ids.add(task_id)
        report["scanned"] += 1
        newest_seen = max(newest_seen, task_id)
        finished = parse_ts(task["finished_at"])
        started = parse_ts(task["started_at"]) or finished
        if finished is None or started is None or finished < since:
            deferred.pop(task_id, None)
            continue
        try:
            result = json.loads(task["result"] or "{}")
        except ValueError:
            result = {}
        organized = int(result.get("organized") or 0)
        if organized != 1 or int(result.get("failed") or 0) or int(result.get("conflicted") or 0) or int(result.get("skipped") or 0):
            deferred.pop(task_id, None)
            entry = _review_entry(task, "task result is not one clean organized bundle", 0, now)
            review[str(task_id)] = entry
            report["needs_review"].append(entry)
            continue
        root = template_root(task["video_template"])
        if root is None or not root.is_dir():
            deferred.pop(task_id, None)
            entry = _review_entry(task, "library path missing", 0, now)
            review[str(task_id)] = entry
            report["needs_review"].append(entry)
            continue
        number = parent_number(task)
        if not number:
            deferred.pop(task_id, None)
            if int(task["parent_candidates"] or 0) > 1:
                reason = "ambiguous DONE SCRAPE parents for one organize task"
            else:
                reason = "no DONE SCRAPE parent with a release number"
            entry = _review_entry(task, reason, 0, now)
            review[str(task_id)] = entry
            report["needs_review"].append(entry)
            continue
        found = bundle_for_task(root, number, started - 2.0, finished + 5.0)
        if len(found) != 1:
            attempts = _attempts(task_id, deferred)
            reason = f"ambiguous bundle candidates: {len(found)}"
            _defer_or_review(
                task,
                reason,
                attempts,
                now,
                deferred,
                review,
                report,
                {"paths": [str(path) for path in found[:5]], "number": number},
            )
            continue
        bundle = found[0]
        marker = bundle / MARKER
        if marker.exists() and not args.force:
            deferred.pop(task_id, None)
            review.pop(str(task_id), None)
            report["skipped"].append({"task": task_id, "path": str(bundle), "reason": "marker exists"})
            continue
        payload = marker_payload(
            task,
            bundle,
            origin=_origin_for_bundle(bundle, bundle_members(bundle), ready_origins, complete=ready_origins_complete),
        )
        if not payload["files"]:
            attempts = _attempts(task_id, deferred)
            _defer_or_review(
                task,
                "bundle has no regular files",
                attempts,
                now,
                deferred,
                review,
                report,
                {"path": str(bundle), "number": number},
            )
            continue
        if args.apply:
            tmp = marker.with_name(f".{MARKER}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
            os.replace(tmp, marker)
            tracked.append(marker)
        deferred.pop(task_id, None)
        review.pop(str(task_id), None)
        report["marked"].append(
            {"task": task_id, "path": str(bundle), "files": len(payload["files"]), "number": number}
        )
        state["updated_at"] = int(time.time())
    # Always advance past tasks that were examined. Deferred tasks are retried
    # by id; review tasks stay queryable until an operator retries or resolves
    # them. Neither can pin the high-water mark.
    state["last_task_id"] = max(last, newest_seen)
    state["deferred"] = {str(key): value for key, value in sorted(deferred.items())}
    state["needs_review"] = dict(sorted(review.items(), key=lambda item: int(item[0])))
    if args.apply:
        write_json(checkpoint, state)
        kept: list[str] = []
        for marker in dict.fromkeys(tracked):
            if prune_bundle(marker.parent, roots):
                report["pruned"].append(str(marker.parent))
            elif marker.is_file():
                kept.append(str(marker))
        state["markers"] = kept
        write_json(checkpoint, state)
    return report


def _print_review(state: dict) -> None:
    print(
        json.dumps(
            {
                "needs_review": state.get("needs_review") or {},
                "deferred": state.get("deferred") or {},
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="/opt/amane/data/amane.db")
    parser.add_argument("--checkpoint", default="/opt/tg-copy/data/amane-marker.state.json")
    parser.add_argument("--lookback-hours", type=int, default=24)
    parser.add_argument("--max-tasks", type=int, default=50)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--prune", default="", help="prune one empty bundle directory after its marker")
    parser.add_argument("--list-review", action="store_true", help="print deferred and needs_review tasks")
    parser.add_argument("--retry-review", type=int, default=0, help="put one needs_review task back into the retry queue")
    parser.add_argument("--resolve-review", type=int, default=0, help="remove one needs_review task after manual handling")
    parser.add_argument("--note", default="", help="operator note stored with resolve-review")
    args = parser.parse_args()
    checkpoint = Path(args.checkpoint)
    if args.list_review:
        _print_review(read_state(checkpoint))
        return 0
    lock_path = checkpoint.with_name(checkpoint.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"skipped": "another marker scan is running"}, ensure_ascii=False))
            return 0
        state = read_state(checkpoint)
        if args.retry_review:
            key = str(args.retry_review)
            review = state.get("needs_review") or {}
            if key not in review:
                print(json.dumps({"error": f"task {key} is not in needs_review"}, ensure_ascii=False))
                return 2
            review.pop(key)
            state["needs_review"] = review
            deferred = state.get("deferred") or {}
            deferred[key] = {"attempts": 0, "next_at": 0, "manual_retry": True}
            state["deferred"] = deferred
            write_json(checkpoint, state)
            print(json.dumps({"retried": int(key)}, ensure_ascii=False))
            return 0
        if args.resolve_review:
            key = str(args.resolve_review)
            review = state.get("needs_review") or {}
            if key not in review:
                print(json.dumps({"error": f"task {key} is not in needs_review"}, ensure_ascii=False))
                return 2
            entry = review.pop(key)
            entry["resolved_at"] = int(time.time())
            entry["resolution"] = args.note
            state.setdefault("resolved_review", {})[key] = entry
            state["needs_review"] = review
            write_json(checkpoint, state)
            print(json.dumps({"resolved": int(key)}, ensure_ascii=False))
            return 0
        if not args.apply:
            print(json.dumps({"dry_run": True, **run(args)}, ensure_ascii=False, indent=2))
            return 0
        print(json.dumps(run(args), ensure_ascii=False, indent=2))
        return 0


if __name__ == "__main__":
    sys.exit(main())
