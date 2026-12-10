from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ops"))
import backup_sqlite


def _seed(path: Path) -> None:
    db = sqlite3.connect(path)
    db.executescript(
        """
        create table alembic_version(version_num text primary key);
        insert into alembic_version values ('0010');
        create table library_files(id integer primary key);
        insert into library_files values (1),(2),(3);
        """
    )
    db.commit()
    db.close()


def test_backup_is_consistent_and_refuses_overwrite(tmp_path: Path) -> None:
    source = tmp_path / "prod.db"
    _seed(source)
    destination = tmp_path / "backup.db"
    result = backup_sqlite.backup(source, destination)
    assert result["integrity"] == "ok"
    assert result["revision"] == "0010"
    assert result["files"] == 3
    db = sqlite3.connect(destination)
    assert db.execute("select count(*) from library_files").fetchone()[0] == 3
    db.close()
    try:
        backup_sqlite.backup(source, destination)
    except FileExistsError:
        pass
    else:
        raise AssertionError("existing backup must not be overwritten")


def test_backup_records_hashes_counts_and_leaves_no_temp(tmp_path: Path) -> None:
    source = tmp_path / "prod.db"
    _seed(source)
    destination = tmp_path / "backup.db"
    result = backup_sqlite.backup(source, destination)
    assert result["sha256"]
    assert result["parts"] == 0
    assert result["jobs"] == 0
    assert result["cleanups"] == 0
    assert not list(tmp_path.glob(".*.tmp"))
    assert destination.stat().st_mode & 0o777 == 0o600


def test_backup_failure_does_not_leave_a_destination(tmp_path: Path, monkeypatch) -> None:
    source = tmp_path / "prod.db"
    _seed(source)
    destination = tmp_path / "backup.db"

    class BrokenConnection:
        def backup(self, _dst):
            raise RuntimeError("disk full")

        def close(self):
            pass

    monkeypatch.setattr(backup_sqlite.sqlite3, "connect", lambda *a, **k: BrokenConnection())
    try:
        backup_sqlite.backup(source, destination)
    except RuntimeError as exc:
        assert "disk full" in str(exc)
    else:
        raise AssertionError("backup must fail")
    assert not destination.exists()
    assert not list(tmp_path.glob(".*.tmp"))
