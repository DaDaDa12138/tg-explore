from __future__ import annotations

import json
import os
import time
from pathlib import Path

from scripts.ops import disk_hygiene as hygiene


def _touch(path: Path, age_days: float, size: int = 1024) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"x" * size)
    stamp = time.time() - age_days * 86400
    os.utime(path, (stamp, stamp))


def _age_dir(path: Path, age_days: float) -> None:
    stamp = time.time() - age_days * 86400
    os.utime(path, (stamp, stamp))


def test_prune_dirs_removes_only_directories_past_the_window(tmp_path, monkeypatch) -> None:
    root = tmp_path / "tasks"
    _touch(root / "task-1" / "app.log", 10)
    _touch(root / "task-2" / "app.log", 1)
    _age_dir(root / "task-1", 10)
    monkeypatch.setattr(hygiene, "DRY_RUN", False)

    report = hygiene.prune_dirs(root, 3 * 86400, time.time())

    assert report["removed"] == 1
    assert not (root / "task-1").exists()
    assert (root / "task-2").exists()


def test_prune_files_keeps_the_newest_entries(tmp_path, monkeypatch) -> None:
    root = tmp_path / "backups"
    for index in range(5):
        _touch(root / f"tgcopy-{index}.db", 10 + index, size=1000)
    monkeypatch.setattr(hygiene, "DRY_RUN", False)

    report = hygiene.prune_files(sorted(root.glob("*.db")), 3 * 86400, time.time(), 2)

    assert report["removed"] == 3
    assert len(list(root.glob("*.db"))) == 2


def test_run_reports_freed_bytes(tmp_path, monkeypatch) -> None:
    tasks = tmp_path / "tasks"
    backups = tmp_path / "backups"
    data = tmp_path / "data"
    _touch(tasks / "task-9" / "app.log", 9, size=2048)
    _age_dir(tasks / "task-9", 9)
    for index in range(4):
        _touch(backups / f"old-{index}.db", 9 + index, size=4096)
    _touch(backups / "new.db", 0, size=4096)
    _touch(data / "amane.db.pre-migrate-old.bak", 30, size=512)
    _touch(data / "amane.db.pre-migrate-new.bak", 1, size=512)
    monkeypatch.setattr(hygiene, "AMANE_TASK_LOGS", tasks)
    monkeypatch.setattr(hygiene, "TGCOPY_BACKUPS", backups)
    monkeypatch.setattr(hygiene, "AMANE_DATA", data)
    monkeypatch.setattr(hygiene, "DRY_RUN", False)

    report = hygiene.run(time.time())

    # task dir 2048, two of the four old backups, the 30-day migration copy
    assert report["freed_bytes"] >= 2048 + 2 * 4096 + 512
    assert not (tasks / "task-9").exists()
    assert (backups / "new.db").exists()
    assert (data / "amane.db.pre-migrate-new.bak").exists()
    assert not (data / "amane.db.pre-migrate-old.bak").exists()
    json.dumps(report)


def test_dry_run_touches_nothing(tmp_path, monkeypatch) -> None:
    root = tmp_path / "tasks"
    _touch(root / "task-1" / "app.log", 30)
    _age_dir(root / "task-1", 30)
    monkeypatch.setattr(hygiene, "DRY_RUN", True)

    report = hygiene.prune_dirs(root, 3 * 86400, time.time())

    assert report["removed"] == 1
    assert (root / "task-1" / "app.log").exists()
