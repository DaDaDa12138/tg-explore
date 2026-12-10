#!/usr/bin/env python3
"""Prune the unbounded log and backup trees that quietly eat the pipeline disk.

Three trees grow without limit and nobody notices until a download stalls:

* /opt/amane/data/logs/tasks - one directory per amane task (~1400 a day,
  30k directories and 1.6 GiB after three weeks, mostly 4 KiB files);
* /opt/tg-copy/data/backups - a nightly tgcopy.db snapshot of ~60 MiB;
* /opt/amane/data/*.pre-migrate-*.bak - migration snapshots nobody reads.

Everything here is history: no running task, job or upload reads these files.
The script deletes by age, keeps a floor of the newest entries so a fresh
install cannot wipe its only backup, and prints one JSON line per run so the
systemd journal shows what was freed.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import time
from pathlib import Path
from typing import Any, Iterable


def env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


AMANE_TASK_LOGS = Path(
    os.environ.get("HYGIENE_AMANE_TASK_LOGS", "/opt/amane/data/logs/tasks")
)
TGCOPY_BACKUPS = Path(
    os.environ.get("HYGIENE_TGCOPY_BACKUPS", "/opt/tg-copy/data/backups")
)
AMANE_DATA = Path(os.environ.get("HYGIENE_AMANE_DATA", "/opt/amane/data"))

TASK_LOG_DAYS = env_int("HYGIENE_TASK_LOG_DAYS", 3)
BACKUP_DAYS = env_int("HYGIENE_BACKUP_DAYS", 3)
BACKUP_KEEP = env_int("HYGIENE_BACKUP_KEEP", 3)
MIGRATE_DAYS = env_int("HYGIENE_MIGRATE_DAYS", 14)
DRY_RUN = os.environ.get("HYGIENE_DRY_RUN", "0") == "1"


def tree_size(path: Path) -> int:
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.lstat(os.path.join(root, name)).st_size
            except OSError:
                continue
    return total


def prune_dirs(root: Path, keep_seconds: float, now: float) -> dict[str, Any]:
    """Delete subdirectories of root whose mtime is older than keep_seconds."""
    removed = 0
    freed = 0
    if not root.is_dir():
        return {"path": str(root), "removed": 0, "freed": 0}
    for entry in root.iterdir():
        try:
            stat = entry.stat()
        except OSError:
            continue
        if now - stat.st_mtime < keep_seconds:
            continue
        if not entry.is_dir():
            continue
        size = tree_size(entry)
        if DRY_RUN:
            removed += 1
            freed += size
            continue
        try:
            shutil.rmtree(entry)
        except OSError:
            continue
        removed += 1
        freed += size
    return {"path": str(root), "removed": removed, "freed": freed}


def prune_files(
    entries: Iterable[Path], keep_seconds: float, now: float, keep_min: int = 0
) -> dict[str, Any]:
    """Delete the oldest files past keep_seconds, always keeping keep_min."""
    candidates = []
    for entry in entries:
        try:
            stat = entry.stat()
        except OSError:
            continue
        if not entry.is_file():
            continue
        candidates.append((stat.st_mtime, entry.stat().st_size, entry))
    candidates.sort(reverse=True)
    removed = 0
    freed = 0
    for mtime, size, entry in candidates[keep_min:]:
        if now - mtime < keep_seconds:
            continue
        if DRY_RUN:
            removed += 1
            freed += size
            continue
        try:
            entry.unlink()
        except OSError:
            continue
        removed += 1
        freed += size
    return {"removed": removed, "freed": freed}


def run(now: float | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    report: dict[str, Any] = {"dry_run": DRY_RUN, "task_logs": {}, "backups": {}, "migrations": {}}
    report["task_logs"] = prune_dirs(AMANE_TASK_LOGS, TASK_LOG_DAYS * 86400, now)
    if TGCOPY_BACKUPS.is_dir():
        report["backups"] = prune_files(
            TGCOPY_BACKUPS.glob("*.db"), BACKUP_DAYS * 86400, now, BACKUP_KEEP
        )
    if AMANE_DATA.is_dir():
        report["migrations"] = prune_files(
            AMANE_DATA.glob("*.pre-migrate-*.bak"), MIGRATE_DAYS * 86400, now, 1
        )
    report["freed_bytes"] = sum(
        int(part.get("freed", 0))
        for part in (report["task_logs"], report["backups"], report["migrations"])
    )
    return report


def main() -> int:
    report = run()
    print(json.dumps(report, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    sys.exit(main())
