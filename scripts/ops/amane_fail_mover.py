#!/usr/bin/env python3
"""Move Amane media files that failed scraping/organizing into the fail tree.

Amane does not mark every scrape failure on MediaFile (it can stay pending),
and files whose names have no parsable number never get a MediaFile row. This
daemon therefore combines three signals:

* terminal failed scrape tasks (immediate),
* MediaFile rows that stayed pending/scraped after all tasks went idle,
* eligible media files still under the qB download root without any MediaFile
  row after a conservative grace period.

It moves the file plus same-stem sidecars, prunes empty directories, and removes
the stale Amane MediaFile row. It never touches the finish tree.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

BASE = os.environ.get("AMANE_BASE", "http://127.0.0.1:8100")
LIBRARY_ID = int(os.environ.get("AMANE_LIBRARY_ID", "1"))
QB_ROOT = Path(os.environ.get("AMANE_QB_ROOT", "/mnt/qb/download")).resolve()
FAIL_ROOT = Path(os.environ.get("AMANE_FAIL_ROOT", "/mnt/gx/complete/fail")).resolve()
FINISH_ROOT = Path(os.environ.get("AMANE_FINISH_ROOT", "/mnt/gx/complete/finish")).resolve()
POLL_SECONDS = max(5, int(os.environ.get("AMANE_FAIL_POLL", "10")))
PENDING_GRACE = max(30, int(os.environ.get("AMANE_PENDING_GRACE", "600")))
ORGANIZE_GRACE = max(30, int(os.environ.get("AMANE_ORGANIZE_GRACE", "180")))
ORPHAN_GRACE = max(30, int(os.environ.get("AMANE_ORPHAN_GRACE", "600")))
REFRESH_SECONDS = max(0, int(os.environ.get("AMANE_REFRESH_SECONDS", "120")))
MIN_FILE_SIZE = max(0, int(os.environ.get("AMANE_MIN_FILE_SIZE", str(50 * 1024 * 1024))))
LAST_REFRESH = 0.0

MEDIA_EXTS = {
    ".mp4", ".mkv", ".avi", ".wmv", ".mov", ".m4v", ".ts", ".flv",
    ".webm", ".mpg", ".mpeg", ".m2ts", ".iso", ".rmvb", ".vob",
}
TEMP_SUFFIXES = (
    ".part", ".!qb", ".tmp", ".crdownload", ".aria2", ".downloading",
    ".partial", ".!ut",
)
SIDECARS = {".srt", ".ass", ".ssa", ".vtt", ".sub", ".nfo", ".jpg", ".jpeg", ".png"}
RESERVED_DIRS = {"_tgcopy", ".qBittorrent"}
DEFAULT_BLACKLIST = [r"(?i)(^|[/._-])sample([/._-]|$)", r"(?i)manko\.fun"]


def token() -> str:
    value = os.environ.get("AMANE_TOKEN", "").strip()
    if value:
        return value
    env_file = Path("/opt/amane/.env")
    for line in env_file.read_text().splitlines():
        if line.startswith("AMANE_TOKEN="):
            return line.split("=", 1)[1].strip()
    raise RuntimeError("AMANE_TOKEN is not configured")


TOKEN = token()


def api(method: str, path: str, body: dict | None = None) -> object:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(
        BASE + path,
        data=data,
        method=method,
        headers={
            "Authorization": f"Bearer {TOKEN}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return None if not raw else json.loads(raw)
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            return None
        raise


def library_settings() -> tuple[int, list[re.Pattern[str]]]:
    result = api("GET", "/api/libraries")
    if not isinstance(result, dict):
        return MIN_FILE_SIZE, [re.compile(p) for p in DEFAULT_BLACKLIST]
    for lib in result.get("items", []):
        if lib.get("id") != LIBRARY_ID:
            continue
        patterns = lib.get("blacklist_patterns") or DEFAULT_BLACKLIST
        compiled = []
        for raw in patterns:
            try:
                compiled.append(re.compile(raw))
            except re.error:
                pass
        return int(lib.get("min_file_size") or MIN_FILE_SIZE), compiled
    return MIN_FILE_SIZE, [re.compile(p) for p in DEFAULT_BLACKLIST]


def parse_timestamp(value: object) -> float | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.timestamp()


def media_age(media: dict, src: Path) -> float:
    """Age since Amane registered/updated the media, not the file's mtime.

    A completed torrent can have an old file mtime and be handed into ready
    only seconds ago.  Using mtime made fail_mover move a fresh handoff
    immediately; use the MediaFile timestamps first and fall back to mtime.
    """
    stamps = [
        stamp
        for stamp in (
            parse_timestamp(media.get("created_at")),
            parse_timestamp(media.get("updated_at")),
        )
        if stamp is not None
    ]
    if stamps:
        return max(0.0, time.time() - max(stamps))
    try:
        return max(0.0, time.time() - src.stat().st_mtime)
    except OSError:
        return 0.0


def arrival_age(src: Path) -> float:
    """Age since the file's directory last changed (handoff arrival).

    qB files keep their old download mtime after being moved into ready.  An
    orphan is not stale merely because the media was downloaded hours ago; the
    ready directory's mtime is refreshed by handoff when it enters the slot.
    """
    try:
        newest = src.stat().st_mtime
        parent = src.parent.stat().st_mtime
        return max(0.0, time.time() - max(newest, parent))
    except OSError:
        return 0.0


def under_qb(path: Path) -> bool:
    try:
        path.resolve().relative_to(QB_ROOT)
        return True
    except (ValueError, OSError):
        return False


def is_temporary(name: str) -> bool:
    lower = name.lower()
    return lower.startswith(".") or lower.endswith(TEMP_SUFFIXES)


def eligible_media(path: Path, min_size: int, blacklist: list[re.Pattern[str]]) -> bool:
    if not path.is_file() or path.is_symlink():
        return False
    if is_temporary(path.name) or path.suffix.lower() not in MEDIA_EXTS:
        return False
    try:
        if path.stat().st_size < min_size:
            return False
    except OSError:
        return False
    text = str(path)
    return not any(pattern.search(text) for pattern in blacklist)


def unique_destination(dest: Path) -> Path:
    if not dest.exists():
        return dest
    stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime())
    return dest.with_name(f"{dest.stem}.dup-{stamp}{dest.suffix}")


def already_organized(src: Path) -> bool:
    """Return true when Amane already copied this media into the finish tree."""
    try:
        src = src.resolve()
        src.relative_to(QB_ROOT)
        size = src.stat().st_size
        # Amane's target template inserts a year (or Unknown) before the
        # release directory, so the ready-relative path is not the finish path.
        for dest in FINISH_ROOT.rglob(src.name):
            try:
                if dest.is_file() and not dest.is_symlink() and dest.stat().st_size == size:
                    return True
            except OSError:
                continue
    except (ValueError, OSError):
        return False
    return False


def move_file(src: Path) -> Path | None:
    if not src.exists() or not src.is_file() or src.is_symlink():
        return None
    rel = src.resolve().relative_to(QB_ROOT)
    dest = FAIL_ROOT / rel
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest = unique_destination(dest)
    shutil.move(str(src), str(dest))
    return dest


def prune_empty(start: Path) -> None:
    parent = start
    while parent != QB_ROOT and under_qb(parent):
        try:
            next(parent.iterdir())
            return
        except StopIteration:
            parent.rmdir()
            parent = parent.parent
        except OSError:
            return


def move_tree(src: Path) -> Path | None:
    moved = move_file(src)
    if moved is None:
        return None
    for sibling in src.parent.glob(src.stem + ".*"):
        if sibling == src or not sibling.is_file() or sibling.suffix.lower() not in SIDECARS:
            continue
        try:
            move_file(sibling)
        except Exception as exc:  # keep the main move successful
            print(f"sidecar move failed {sibling}: {exc}", flush=True)
    prune_empty(src.parent)
    return moved


def move_media(media_id: int, reason: str) -> bool:
    media = api("GET", f"/api/media/{media_id}")
    if not isinstance(media, dict):
        return False
    raw = media.get("path")
    if not raw:
        return False
    src = Path(raw)
    if not under_qb(src):
        return False
    if not src.exists():
        print(f"media {media_id}: missing, removing stale record ({src})", flush=True)
        api("DELETE", f"/api/media/{media_id}")
        return True
    if already_organized(src):
        try:
            src.unlink()
        except OSError as exc:
            print(f"media {media_id}: duplicate ready copy could not be removed: {exc}", flush=True)
            return False
        api("DELETE", f"/api/media/{media_id}")
        print(f"media {media_id}: removed duplicate ready copy (already in finish)", flush=True)
        return True
    moved = move_tree(src)
    if moved is None:
        return False
    api("DELETE", f"/api/media/{media_id}")
    print(f"media {media_id}: moved to {moved} ({reason})", flush=True)
    return True


def _move_failed_task(task: dict) -> None:
    payload = task.get("payload") or {}
    media_id = payload.get("media_file_id")
    if isinstance(media_id, int):
        try:
            move_media(media_id, f"scrape task {task.get('id')} failed")
        except Exception as exc:
            print(f"failed task {task.get('id')}: {exc}", flush=True)


def failed_tasks() -> None:
    # A watcher-created scrape task is a root; a refresh-created scrape task is
    # a child. Check both, otherwise a failed refresh child stays pending until
    # the age fallback.
    result = api("GET", "/api/tasks?type=scrape&status=failed&limit=50")
    if isinstance(result, dict):
        for task in result.get("items", []):
            _move_failed_task(task)

    recent = api("GET", "/api/tasks?limit=30")
    if not isinstance(recent, dict):
        return
    for root in recent.get("items", []):
        child_status = root.get("child_status") or {}
        if not child_status.get("failed"):
            continue
        root_id = root.get("id")
        if not isinstance(root_id, int):
            continue
        children = api("GET", f"/api/tasks/{root_id}/children?limit=50")
        if not isinstance(children, dict):
            continue
        for child in children.get("items", []):
            if child.get("type") != "scrape" or child.get("status") != "failed":
                continue
            child_id = child.get("id")
            if not isinstance(child_id, int):
                continue
            detail = api("GET", f"/api/tasks/{child_id}")
            if isinstance(detail, dict):
                _move_failed_task(detail)


def media_items() -> list[dict]:
    items: list[dict] = []
    offset = 0
    while True:
        result = api("GET", f"/api/media?library_id={LIBRARY_ID}&limit=200&offset={offset}")
        if not isinstance(result, dict):
            return items
        batch = result.get("items", [])
        items.extend(batch)
        offset += len(batch)
        if not batch or offset >= int(result.get("total", offset)):
            return items


def stale_media(items: list[dict]) -> None:
    active = api("GET", "/api/tasks?status=queued&status=running&limit=200")
    if isinstance(active, dict) and active.get("total", 0):
        return
    for media in items:
        media_id = media.get("id")
        raw = media.get("path")
        if not isinstance(media_id, int) or not raw:
            continue
        status = media.get("status")
        if status not in {"pending", "failed", "scraped"}:
            continue
        src = Path(raw)
        if not under_qb(src) or not src.exists():
            continue
        age = media_age(media, src)
        grace = PENDING_GRACE if status in {"pending", "failed"} else ORGANIZE_GRACE
        if age < grace:
            continue
        try:
            move_media(media_id, f"{status} for {int(age)}s")
        except Exception as exc:
            print(f"stale media {media_id}: {exc}", flush=True)


def orphan_media(items: list[dict], min_size: int, blacklist: list[re.Pattern[str]]) -> None:
    active = api("GET", "/api/tasks?status=queued&status=running&limit=200")
    if isinstance(active, dict) and active.get("total", 0):
        return
    known = set()
    for media in items:
        raw = media.get("path")
        if raw:
            try:
                known.add(Path(raw).resolve())
            except OSError:
                pass
    for dirpath, dirnames, filenames in os.walk(QB_ROOT, followlinks=False):
        dirnames[:] = [
            name for name in dirnames
            if not name.startswith(".") and name not in RESERVED_DIRS
        ]
        for name in filenames:
            src = Path(dirpath) / name
            try:
                resolved = src.resolve()
            except OSError:
                continue
            if resolved in known:
                continue
            if not eligible_media(src, min_size, blacklist):
                continue
            age = arrival_age(src)
            if age < ORPHAN_GRACE:
                continue
            try:
                moved = move_tree(src)
                if moved is not None:
                    print(f"orphan: moved {src} to {moved} (no MediaFile row, {int(age)}s)", flush=True)
            except Exception as exc:
                print(f"orphan {src}: {exc}", flush=True)


def refresh_library() -> None:
    """Periodic fallback for files created too quickly for the inotify watch."""
    if REFRESH_SECONDS <= 0:
        return
    global LAST_REFRESH
    now = time.time()
    if now - LAST_REFRESH < REFRESH_SECONDS:
        return
    active = api("GET", "/api/tasks?status=queued&status=running&limit=1")
    if isinstance(active, dict) and active.get("total", 0):
        return
    LAST_REFRESH = now
    api(
        "POST",
        "/api/tasks",
        {
            "type": "refresh",
            "library_id": LIBRARY_ID,
            "scan": ["add"],
            "scrape": ["pending"],
        },
    )
    print("refresh submitted", flush=True)


def main() -> int:
    FAIL_ROOT.mkdir(parents=True, exist_ok=True)
    once = "--once" in sys.argv
    print(f"fail mover: library={LIBRARY_ID} qb={QB_ROOT} fail={FAIL_ROOT}", flush=True)
    while True:
        try:
            failed_tasks()
            items = media_items()
            stale_media(items)
            min_size, blacklist = library_settings()
            orphan_media(items, min_size, blacklist)
            if not once:
                refresh_library()
        except Exception as exc:
            print(f"cycle error: {exc}", flush=True)
        if once:
            return 0
        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    raise SystemExit(main())
