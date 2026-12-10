from __future__ import annotations

import fcntl
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ops"))
import deploy_app


def _seed(path: Path, *, active_job: bool = False) -> None:
    db = sqlite3.connect(path)
    db.executescript(
        """
        create table alembic_version(version_num text primary key);
        insert into alembic_version values ('0010');
        create table library_files(id integer primary key);
        insert into library_files values (1);
        create table library_parts(id integer primary key);
        insert into library_parts values (1);
        create table library_jobs(id integer primary key, status text);
        """
    )
    if active_job:
        db.execute("insert into library_jobs(status) values ('running')")
    db.commit()
    db.close()


def _completed(command, stdout=""):
    import subprocess

    return subprocess.CompletedProcess(command, 0, stdout, "")


def _fake_run(calls: list[list[str]], *, health: str = "running healthy", images: str = "test"):
    def run(command, *, dry_run=False):
        calls.append(command)
        if "config" in command and "--images" in command:
            return _completed(command, images + "\n")
        if "ps" in command and "-q" in command:
            return _completed(command, "container-id\n")
        if command[:2] == ["docker", "inspect"] and "--format" in command:
            return _completed(command, health + "\n")
        return _completed(command)

    return run


def test_backup_runs_before_compose_update(tmp_path, monkeypatch):
    db = tmp_path / "prod.db"
    _seed(db)
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  tg-copy:\n    image: test\n")
    calls: list[list[str]] = []
    monkeypatch.setattr(deploy_app, "_run", _fake_run(calls, images="test"))

    result = deploy_app.deploy(
        compose=compose,
        db=db,
        backup_dir=tmp_path / "backups",
        image="test",
        service="tg-copy",
        expected_revision="0010",
    )
    assert result["backup"]["integrity"] == "ok"
    assert Path(result["backup"]["destination"]).is_file()
    assert calls[0][:3] == ["docker", "image", "inspect"]
    assert any("config" in command for command in calls)
    assert calls[-1][-1] == "container-id"
    assert any("up" in command for command in calls)


def test_backup_failure_blocks_compose_update(tmp_path, monkeypatch):
    db = tmp_path / "prod.db"
    _seed(db)
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  tg-copy:\n    image: test\n")
    calls: list[list[str]] = []
    monkeypatch.setattr(deploy_app, "_run", _fake_run(calls, images="test"))

    def fail(*_args, **_kwargs):
        raise RuntimeError("backup disk full")

    monkeypatch.setattr(deploy_app.backup_sqlite, "backup", fail)
    with pytest.raises(RuntimeError, match="backup disk full"):
        deploy_app.deploy(
            compose=compose,
            db=db,
            backup_dir=tmp_path / "backups",
            image="test",
            service="tg-copy",
        )
    assert not any("up" in command for command in calls)


def test_active_jobs_block_deploy(tmp_path, monkeypatch):
    db = tmp_path / "prod.db"
    _seed(db, active_job=True)
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  tg-copy:\n    image: test\n")
    calls: list[list[str]] = []
    monkeypatch.setattr(deploy_app, "_run", _fake_run(calls, images="test"))
    with pytest.raises(RuntimeError, match="queued/running"):
        deploy_app.deploy(
            compose=compose, db=db, backup_dir=tmp_path / "backups", image="test", service="tg-copy"
        )


def test_compose_image_must_match_requested_image(tmp_path, monkeypatch):
    db = tmp_path / "prod.db"
    _seed(db)
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  tg-copy:\n    image: other\n")
    calls: list[list[str]] = []
    monkeypatch.setattr(deploy_app, "_run", _fake_run(calls, images="other"))
    with pytest.raises(RuntimeError, match="does not select requested image"):
        deploy_app.deploy(
            compose=compose, db=db, backup_dir=tmp_path / "backups", image="test", service="tg-copy"
        )


def test_concurrent_deploy_is_rejected(tmp_path, monkeypatch):
    db = tmp_path / "prod.db"
    _seed(db)
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  tg-copy:\n    image: test\n")
    backups = tmp_path / "backups"
    backups.mkdir()
    handle = (backups / ".deploy.lock").open("a+")
    fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    try:
        with pytest.raises(RuntimeError, match="another deployment"):
            deploy_app.deploy(
                compose=compose, db=db, backup_dir=backups, image="test", service="tg-copy"
            )
    finally:
        fcntl.flock(handle, fcntl.LOCK_UN)
        handle.close()


def test_unhealthy_container_fails_deploy(tmp_path, monkeypatch):
    db = tmp_path / "prod.db"
    _seed(db)
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  tg-copy:\n    image: test\n")
    calls: list[list[str]] = []
    monkeypatch.setattr(
        deploy_app, "_run", _fake_run(calls, images="test", health="exited none")
    )
    with pytest.raises(RuntimeError, match="stopped during startup"):
        deploy_app.deploy(
            compose=compose,
            db=db,
            backup_dir=tmp_path / "backups",
            image="test",
            service="tg-copy",
            health_timeout=1,
        )
