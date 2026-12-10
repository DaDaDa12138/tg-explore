from __future__ import annotations

import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ops"))
import deploy_app


def _seed(path: Path) -> None:
    db = sqlite3.connect(path)
    db.executescript(
        """
        create table alembic_version(version_num text primary key);
        insert into alembic_version values ('0010');
        create table library_files(id integer primary key);
        insert into library_files values (1);
        """
    )
    db.commit()
    db.close()


def test_backup_runs_before_compose_update(tmp_path, monkeypatch):
    db = tmp_path / "prod.db"
    _seed(db)
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  tg-copy:\n    image: test\n")
    calls: list[list[str]] = []

    def fake_run(command, *, dry_run=False):
        calls.append(command)

    monkeypatch.setattr(deploy_app, "_run", fake_run)
    result = deploy_app.deploy(
        compose=compose,
        db=db,
        backup_dir=tmp_path / "backups",
        image="tg-copy:test",
        service="tg-copy",
    )
    assert result["backup"]["integrity"] == "ok"
    assert Path(result["backup"]["destination"]).is_file()
    assert calls[0][:3] == ["docker", "image", "inspect"]
    assert calls[-1][-1] == "tg-copy"
    assert "up" in calls[-1]
    assert "--no-deps" in calls[-1]


def test_backup_failure_blocks_compose_update(tmp_path, monkeypatch):
    db = tmp_path / "prod.db"
    _seed(db)
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  tg-copy:\n    image: test\n")
    calls: list[list[str]] = []
    monkeypatch.setattr(deploy_app, "_run", lambda command, dry_run=False: calls.append(command))

    def fail(*_args, **_kwargs):
        raise RuntimeError("backup disk full")

    monkeypatch.setattr(deploy_app.backup_sqlite, "backup", fail)
    with pytest.raises(RuntimeError, match="backup disk full"):
        deploy_app.deploy(
            compose=compose,
            db=db,
            backup_dir=tmp_path / "backups",
            image="tg-copy:test",
            service="tg-copy",
        )
    assert calls and calls[-1][:2] == ["docker", "compose"]
    assert not any("up" in command for command in calls if command[:2] == ["docker", "compose"])
