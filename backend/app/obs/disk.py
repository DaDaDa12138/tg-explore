"""How much disk this project uses, and how much is left on its volume.

The container's /data is a Docker named volume that lives on the host's root
filesystem, so statvfs() from inside the process already reports the host's real
capacity: the operator sees the same free space `df` shows on the machine. What the
container cannot see is Docker itself (no socket), so the images, build cache and
volumes are reported by the host sampler instead (see scripts/host-traffic.sh).

The walk is cheap today (a few thousand files) but it is still done in a worker
thread and cached: /api/traffic is polled every 30 s by the traffic page and
/metrics by Prometheus, and neither should block the event loop on a directory scan.
"""
from __future__ import annotations

import asyncio
import os
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.config import Settings
from app.utils import now, utc_iso

WARN_RATIO = 0.85
DANGER_RATIO = 0.95
CACHE_SECONDS = 30.0
# A pathological cache must not turn one poll into a multi-second scan.
MAX_FILES = 200_000

# SQLite keeps its write-ahead log and shared memory next to the database; counting
# only the main file would understate the real footprint by up to a few megabytes.
DB_FILES = ("tgcopy.db", "tgcopy.db-wal", "tgcopy.db-shm", "tgcopy.db-journal")
CATEGORY_KEYS = ("database", "backups", "thumbs", "media", "rss", "logs", "other")


def _tone(percent: float) -> str:
    if percent >= DANGER_RATIO:
        return "danger"
    if percent >= WARN_RATIO:
        return "warn"
    return "ok"


def _kind(relative: Path) -> str:
    """Bucket a file by its top-level name inside the data directory."""
    first = relative.parts[0] if relative.parts else ""
    if first in DB_FILES:
        return "database"
    # Rotating copies of the database live in data/backups: they are real bytes on
    # the volume and their price belongs next to the database's own line.
    if first == "backups":
        return "backups"
    if first == "thumbs":
        return "thumbs"
    if first == "media":
        return "media"
    # The RSS object store lives in data/rss and only grows: it deserves its own
    # line so the operator can see the price of keeping pictures.
    if first == "rss":
        return "rss"
    # Rotated application logs: a few megabytes, but the only record of yesterday.
    if first == "logs":
        return "logs"
    return "other"


def _empty_tree() -> dict[str, Any]:
    return {
        "bytes": 0,
        "files": 0,
        "by": {key: {"bytes": 0, "files": 0} for key in CATEGORY_KEYS},
        "oldest_thumbs": None,
        "errors": 0,
        "partial": False,
    }


def _walk(root: Path) -> dict[str, Any]:
    """Sum the files under `root` into the four categories, in one pass."""
    tree = _empty_tree()
    if not root.is_dir():
        return tree
    stack = [root]
    while stack:
        current = stack.pop()
        try:
            entries = list(os.scandir(current))
        except OSError:
            tree["errors"] += 1
            continue
        for entry in entries:
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(Path(entry.path))
                    continue
                if not entry.is_file(follow_symlinks=False):
                    continue
                stat = entry.stat(follow_symlinks=False)
            except OSError:
                tree["errors"] += 1
                continue
            kind = _kind(Path(entry.path).relative_to(root))
            bucket = tree["by"][kind]
            bucket["bytes"] += stat.st_size
            bucket["files"] += 1
            tree["bytes"] += stat.st_size
            tree["files"] += 1
            if kind == "thumbs" and (tree["oldest_thumbs"] is None or stat.st_mtime < tree["oldest_thumbs"]):
                tree["oldest_thumbs"] = stat.st_mtime
            if tree["files"] >= MAX_FILES:
                tree["partial"] = True
                return tree
    return tree


def volume(path: Path) -> dict[str, Any]:
    """Free and used bytes of the filesystem that holds `path`."""
    try:
        usage = shutil.disk_usage(path)
    except OSError:
        return {"total": 0, "used": 0, "free": 0, "percent": 0.0, "tone": "ok"}
    total = int(usage.total)
    used = int(usage.used)
    percent = round(used / total, 4) if total else 0.0
    return {"total": total, "used": used, "free": int(usage.free), "percent": percent, "tone": _tone(percent)}


_lock = asyncio.Lock()
_cache: dict[str, Any] = {"key": None, "at": 0.0, "value": None}


def _oldest_iso(stamp: float | None) -> str | None:
    if stamp is None:
        return None
    return utc_iso(datetime.fromtimestamp(stamp, tz=timezone.utc).replace(tzinfo=None))


async def usage(settings: Settings, *, refresh: bool = False) -> dict[str, Any]:
    """Current footprint of the data volume, cached for CACHE_SECONDS."""
    root = Path(settings.data_dir)
    key = str(root)
    if not refresh and _cache["value"] is not None and _cache["key"] == key:
        if time.monotonic() - _cache["at"] < CACHE_SECONDS:
            return _cache["value"]
    async with _lock:
        if not refresh and _cache["value"] is not None and _cache["key"] == key:
            if time.monotonic() - _cache["at"] < CACHE_SECONDS:
                return _cache["value"]
        tree = await asyncio.to_thread(_walk, root)
        space = await asyncio.to_thread(volume, root)
        total = int(space["total"])
        value = {
            "path": str(root),
            "volume": space,
            "project": {
                "bytes": tree["bytes"],
                "files": tree["files"],
                "share": round(tree["bytes"] / total, 6) if total else 0.0,
                "server": settings.db_file is None,
                "partial": tree["partial"],
                "errors": tree["errors"],
                "categories": [
                    {"key": category, "bytes": tree["by"][category]["bytes"], "files": tree["by"][category]["files"]}
                    for category in CATEGORY_KEYS
                ],
            },
            "thumbs": {"oldest_at": _oldest_iso(tree["oldest_thumbs"])},
            "retention": {
                "thumbs_days": settings.thumb_retention_days,
                "deliveries_days": settings.delivery_retention_days,
                "traffic_days": settings.traffic_retention_days,
            },
            "thresholds": {"warn": WARN_RATIO, "danger": DANGER_RATIO},
            "scanned_at": utc_iso(now()),
        }
        _cache.update({"key": key, "at": time.monotonic(), "value": value})
        return value