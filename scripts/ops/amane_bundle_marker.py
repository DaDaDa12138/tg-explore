#!/usr/bin/env python3
"""Turn a completed Amane ORGANIZE task into a tg-copy bundle claim.

Amane moves the video atomically, then writes NFO/poster/fanart/subtitles
directly at their final names. Its own task row reaches DONE only after that
handler returns, so the task completion is the producer event; this script maps
the task window to the bundle directories it touched and writes one
``.tgcopy-done`` claim containing every member's size and mtime_ns.

The mapping is deliberately narrow: only directories changed inside the task's
own start/finish window, and only directories that contain a video or a bundle
sidecar, are marked. A task with no such directory writes nothing. Existing
claims are never overwritten unless --force is given.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import os
import sqlite3
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

MARKER = ".tgcopy-done"
VIDEO_EXT = {".mp4", ".mkv", ".avi", ".mov", ".m4v", ".webm", ".ts", ".m2ts", ".wmv", ".flv"}
SIDECAR_NAMES = {"poster.jpg", "thumb.jpg", "fanart.jpg", "folder.jpg", "banner.jpg"}
TEMP_SUFFIXES = (".part", ".tmp", ".crdownload", ".aria2", ".downloading", ".!qb")
RETRY_MAX = 10
RETRY_BASE = 60.0
RETRY_CAP = 3600.0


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
                }
            )
    return members


def looks_like_bundle(root: Path, names: set[str]) -> bool:
    if any(Path(name).suffix.lower() in VIDEO_EXT for name in names):
        return True
    if any(name.lower() in SIDECAR_NAMES for name in names):
        return True
    return any(name.lower().endswith(".nfo") for name in names)


def candidates(library_root: Path, start: float, end: float) -> list[Path]:
    found: list[Path] = []
    for base, dirs, files in os.walk(library_root):
        dirs[:] = [d for d in dirs if not d.startswith(".")]
        try:
            mtime = (Path(base) / ".").stat().st_mtime
        except OSError:
            continue
        names = set(files)
        if not looks_like_bundle(Path(base), names):
            continue
        # The bundle directory mtime can move after the task: tg-copy deletes
        # the uploaded video minutes later. A member file's mtime is the more
        # stable producer evidence, so accept either.
        in_window = start <= mtime <= end
        if not in_window:
            for name in files:
                try:
                    if start <= (Path(base) / name).stat().st_mtime <= end:
                        in_window = True
                        break
                except OSError:
                    continue
        if not in_window:
            continue
        found.append(Path(base))
    # Keep the shallowest bundle directories; a nested extrafanart folder is a
    # member of its parent, not a separate claim.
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


def prune_bundle(bundle: Path, roots: list[Path]) -> bool:
    """Remove a marker and its now-empty bundle directory.

    The bundle must be a real directory below a configured Amane output root.
    A marker is renamed aside before rmdir, then restored if the directory is no
    longer empty. A single remaining media/sidecar file keeps the claim, because
    it still needs the producer proof for its own later deletion.
    """
    if bundle.is_symlink() or not bundle.is_dir() or not _under_roots(bundle, roots):
        return False
    marker = bundle / MARKER
    if not marker.exists():
        # A crash between the marker rename and rmdir leaves one hidden temp
        # marker. Restore it only when it is the sole entry; otherwise leave
        # the directory for a human instead of guessing which claim is real.
        stale = sorted(bundle.glob(f"{MARKER}.*.prune")) + sorted(
            bundle.parent.glob(f"{MARKER}.{bundle.name}.*.prune")
        )
        if len(stale) != 1 or stale[0].is_symlink() or not stale[0].is_file():
            return False
        if any(path != stale[0] for path in bundle.iterdir()):
            return False
        try:
            os.replace(stale[0], marker)
        except OSError:
            return False
    if marker.is_symlink() or not marker.is_file():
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


def marker_payload(task: sqlite3.Row, root: Path) -> dict:
    members = bundle_members(root)
    return {
        "format": "tgcopy-bundle/1",
        "producer": "amane",
        "task_id": int(task["id"]),
        "library_id": int(task["library_id"]),
        "task_started_at": task["started_at"],
        "task_finished_at": task["finished_at"],
        "created_at": int(time.time()),
        "files": members,
    }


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
    since = now - max(1, args.lookback_hours) * 3600
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        if last:
            rows = list(
                conn.execute(
                    """
                    SELECT t.id, t.status, t.started_at, t.finished_at, t.payload, t.result,
                           json_extract(t.payload, '$.library_id') AS library_id,
                           l.video_template AS video_template
                    FROM tasks t JOIN libraries l ON l.id = json_extract(t.payload, '$.library_id')
                    WHERE t.type = 'ORGANIZE' AND t.status = 'DONE' AND t.id > ?
                    ORDER BY t.id
                    LIMIT ?
                    """,
                    (last, max(1, args.max_tasks)),
                )
            )
        else:
            # First run: the table has years of tasks, so start from the newest
            # window instead of the oldest 50 rows.
            rows = list(
                conn.execute(
                    """
                    SELECT t.id, t.status, t.started_at, t.finished_at, t.payload, t.result,
                           json_extract(t.payload, '$.library_id') AS library_id,
                           l.video_template AS video_template
                    FROM tasks t JOIN libraries l ON l.id = json_extract(t.payload, '$.library_id')
                    WHERE t.type = 'ORGANIZE' AND t.status = 'DONE' AND t.finished_at >= ?
                    ORDER BY t.id DESC
                    LIMIT ?
                    """,
                    (datetime.fromtimestamp(since, timezone.utc).strftime("%Y-%m-%d %H:%M:%S"), max(1, args.max_tasks)),
                )
            )
            rows.reverse()
        due = [task_id for task_id, info in deferred.items() if float(info.get("next_at") or 0) <= now][:20]
        if due:
            marks = ",".join("?" for _ in due)
            rows += list(
                conn.execute(
                    f"""
                    SELECT t.id, t.status, t.started_at, t.finished_at, t.payload, t.result,
                           json_extract(t.payload, '$.library_id') AS library_id,
                           l.video_template AS video_template
                    FROM tasks t JOIN libraries l ON l.id = json_extract(t.payload, '$.library_id')
                    WHERE t.type = 'ORGANIZE' AND t.status = 'DONE' AND t.id IN ({marks})
                    ORDER BY t.id
                    """,
                    due,
                )
            )
        roots = [root for root in (template_root(row["video_template"]) for row in conn.execute("SELECT video_template FROM libraries")) if root is not None]
        roots = [root.resolve() for root in roots if root.is_dir()]
    finally:
        conn.close()
    report = {"scanned": 0, "marked": [], "skipped": [], "errors": [], "pruned": [], "deferred": []}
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
        was_deferred = task_id in deferred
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
            report["skipped"].append({"task": task_id, "reason": "task result is not one clean organized bundle"})
            continue
        root = template_root(task["video_template"])
        if root is None or not root.is_dir():
            deferred.pop(task_id, None)
            report["skipped"].append({"task": task_id, "reason": "library path missing"})
            continue
        found = candidates(root, started - 2.0, finished + 5.0)
        if len(found) != 1:
            # A concurrent task, a late filesystem sync or a task whose output
            # is still settling can make the window ambiguous. Defer this one
            # task with a bounded backoff instead of holding the global
            # high-water mark: otherwise one permanently ambiguous task makes
            # every later run rescan the whole tail and blocks new tasks.
            if was_deferred:
                attempts = int(deferred[task_id].get("attempts") or 1) + 1
            else:
                attempts = 1
            if attempts > RETRY_MAX:
                deferred.pop(task_id, None)
                report["skipped"].append({"task": task_id, "reason": "ambiguous bundle candidates: retry budget exhausted"})
            else:
                deferred[task_id] = {
                    "attempts": attempts,
                    "next_at": now + min(RETRY_CAP, RETRY_BASE * (2 ** (attempts - 1))),
                }
                report["deferred"].append(
                    {
                        "task": task_id,
                        "reason": f"ambiguous bundle candidates: {len(found)}",
                        "attempts": attempts,
                        "paths": [str(path) for path in found[:5]],
                    }
                )
            continue
        for bundle in found:
            marker = bundle / MARKER
            if marker.exists() and not args.force:
                deferred.pop(task_id, None)
                report["skipped"].append({"task": task_id, "path": str(bundle), "reason": "marker exists"})
                continue
            payload = marker_payload(task, bundle)
            if not payload["files"]:
                if was_deferred:
                    attempts = int(deferred[task_id].get("attempts") or 1) + 1
                else:
                    attempts = 1
                if attempts > RETRY_MAX:
                    deferred.pop(task_id, None)
                    report["skipped"].append({"task": task_id, "path": str(bundle), "reason": "bundle has no regular files: retry budget exhausted"})
                else:
                    deferred[task_id] = {
                        "attempts": attempts,
                        "next_at": now + min(RETRY_CAP, RETRY_BASE * (2 ** (attempts - 1))),
                    }
                    report["deferred"].append(
                        {
                            "task": task_id,
                            "path": str(bundle),
                            "reason": "bundle has no regular files",
                            "attempts": attempts,
                        }
                    )
                continue
            if args.apply:
                tmp = marker.with_name(f".{MARKER}.{os.getpid()}.tmp")
                tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
                os.replace(tmp, marker)
                tracked.append(marker)
            deferred.pop(task_id, None)
            report["marked"].append({"task": task_id, "path": str(bundle), "files": len(payload["files"])})
        state["updated_at"] = int(time.time())
    # Always advance past tasks that were examined. An ambiguous task stays in
    # the bounded deferred map and is retried by id; it no longer pins the
    # high-water mark and forces every later task to be scanned again.
    state["last_task_id"] = max(last, newest_seen)
    state["deferred"] = {str(key): value for key, value in sorted(deferred.items())}
    if args.apply:
        write_json(checkpoint, state)
    if args.apply:
        kept: list[str] = []
        for marker in dict.fromkeys(tracked):
            if prune_bundle(marker.parent, roots):
                report["pruned"].append(str(marker.parent))
            elif marker.is_file():
                kept.append(str(marker))
        state["markers"] = kept
        write_json(checkpoint, state)
    return report


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", default="/opt/amane/data/amane.db")
    parser.add_argument("--checkpoint", default="/opt/tg-copy/data/amane-marker.state.json")
    parser.add_argument("--lookback-hours", type=int, default=24)
    parser.add_argument("--max-tasks", type=int, default=50)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--prune", default="", help="prune one empty bundle directory after its marker")
    args = parser.parse_args()
    lock_path = Path(args.checkpoint).with_name(Path(args.checkpoint).name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+") as lock:
        try:
            fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print(json.dumps({"skipped": "another marker scan is running"}, ensure_ascii=False))
            return 0
        if not args.apply:
            print(json.dumps({"dry_run": True, **run(args)}, ensure_ascii=False, indent=2))
            return 0
        print(json.dumps(run(args), ensure_ascii=False, indent=2))
        return 0


if __name__ == "__main__":
    sys.exit(main())
