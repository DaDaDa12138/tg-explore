"""Rotating on-disk copies of the SQLite database.

The download button in the system panel is fine for a one-off copy, but it depends on
the operator remembering to press it. A copy written every day is what turns
"the database is corrupt" into "restore yesterday's file". The copy uses SQLite's
online backup API, so it is consistent while writes continue, and the rotation keeps
the newest few files so the volume cannot grow without bound.
"""
from __future__ import annotations

import asyncio
import fcntl
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from app.utils import utc_iso

# Only files this module wrote are listed or rotated: a stray file in the folder
# (a manual download, an editor backup) is none of the rotation's business.
NAME_RE = re.compile(r"^tgcopy-\d{8}-\d{6}\.db$")
FOLDER = "backups"


def folder(settings) -> Path:
    """Where automatic copies live: data/backups next to the database."""
    return Path(settings.data_dir) / FOLDER


def _copy_sqlite(source: Path, target: Path) -> None:
    """Consistent copy of a live SQLite database (safe while writes continue)."""
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    dst = sqlite3.connect(target)
    try:
        src.backup(dst)
        # The copy inherits the source's journal mode (WAL). A WAL file opened by any
        # reader leaves a -shm/-wal pair next to it, so a backup folder full of copies
        # would slowly fill with sidecar files. DELETE makes each copy self-contained.
        dst.execute("PRAGMA journal_mode=DELETE")
        dst.commit()
    finally:
        dst.close()
        src.close()


async def copy(source: Path, target: Path) -> None:
    """A consistent copy of `source` into `target`, without blocking the loop."""
    await asyncio.to_thread(_copy_sqlite, source, target)


def _entry(path: Path) -> dict[str, Any]:
    stat = path.stat()
    return {
        "name": path.name,
        "bytes": int(stat.st_size),
        "at": utc_iso(datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc).replace(tzinfo=None)),
    }


def list_backups(root: Path) -> list[dict[str, Any]]:
    """Newest first; only the files this module would rotate."""
    if not root.is_dir():
        return []
    items: list[dict[str, Any]] = []
    for path in root.iterdir():
        if not path.is_file() or not NAME_RE.match(path.name):
            continue
        try:
            items.append(_entry(path))
        except OSError:
            continue
    items.sort(key=lambda item: item["name"], reverse=True)
    return items


def sidecars(path: Path) -> tuple[Path, Path]:
    """The -wal/-shm pair a reader can leave beside a database file."""
    return path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm")


def rotate(root: Path, keep: int) -> list[str]:
    """Drop all but the newest `keep` copies, and return the names that left."""
    # Keeping zero files would make the feature pointless: one copy is the floor.
    limit = max(1, int(keep or 1))
    removed: list[str] = []
    for item in list_backups(root)[limit:]:
        path = root / item["name"]
        try:
            path.unlink()
        except OSError:
            continue
        # Older copies were written before the journal mode was pinned to DELETE, and
        # anything that read one left sidecars behind; the .db is gone, so take them too.
        for extra in sidecars(path):
            try:
                extra.unlink()
            except OSError:
                pass
        removed.append(item["name"])
    return removed


def _create_sync(settings) -> dict[str, Any]:
    source = settings.db_file
    root = folder(settings)
    root.mkdir(parents=True, exist_ok=True)
    # One producer at a time inside the app. The host maintenance owns its own
    # directory and lock; this lock only serialises app-side manual and scheduled
    # copies so two rotations cannot race each other.
    lock_fd = os.open(root / ".app-backup.lock", os.O_RDWR | os.O_CREAT, 0o600)
    host_lock_fd = None
    try:
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        host_lock_path = getattr(settings, "storage_lock_path", None)
        if host_lock_path:
            host_lock_fd = os.open(host_lock_path, os.O_RDONLY)
            try:
                fcntl.flock(host_lock_fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError as exc:
                raise RuntimeError("主机部署或存储维护正在运行，请稍后再试") from exc
        target = root / f"tgcopy-{datetime.now():%Y%m%d-%H%M%S}.db"
        staging = target.with_suffix(".tmp")
        try:
            _copy_sqlite(source, staging)
            os.replace(staging, target)
        finally:
            if staging.exists():
                try:
                    staging.unlink()
                except OSError:
                    pass
        removed = rotate(root, settings.backup_keep)
        items = list_backups(root)
        return {
            "file": _entry(target),
            "removed": removed,
            "total_bytes": sum(int(item["bytes"]) for item in items),
        }
    finally:
        if host_lock_fd is not None:
            try:
                fcntl.flock(host_lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(host_lock_fd)
        try:
            fcntl.flock(lock_fd, fcntl.LOCK_UN)
        finally:
            os.close(lock_fd)


async def create(settings) -> dict[str, Any]:
    """Write one copy and rotate. Raises on a server database or a failed copy."""
    source = settings.db_file
    if source is None or not source.is_file():
        raise RuntimeError("只有 SQLite 数据库支持自动备份；Postgres 请使用 pg_dump")
    return await asyncio.to_thread(_create_sync, settings)
