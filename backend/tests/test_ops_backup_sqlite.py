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
