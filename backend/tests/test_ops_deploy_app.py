from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ops"))
import deploy_app
import storage_maintenance
from test_ops_storage_maintenance import FakeDocker, _image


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
        if command[:3] == ["docker", "image", "inspect"] and "--format" not in command:
            return _completed(
                command,
                '[{"Id":"sha256:test","Size":1048576,"Config":{"Labels":'
                '{"org.opencontainers.image.title":"tg-copy","org.opencontainers.image.revision":"200ea31",'
                '"org.opencontainers.image.version":"0.1.52"}}}]',
            )
        if command[:2] == ["docker", "inspect"] and "--format" in command:
            return _completed(command, health + "\n")
        return _completed(command)

    return run


def _deploy_docker(*, images=None, containers=None, compose_images=None, current=None, refuse_remove=()):
    return FakeDocker(
        images=images,
        containers=containers,
        compose_images=compose_images,
        current=current,
        refuse_remove=refuse_remove,
    )


def _permissive_policy(tmp_path: Path) -> Path:
    path = tmp_path / "storage-policy.json"
    path.write_text(
        json.dumps(
            {
                "host_free_warn_ratio": 0,
                "host_free_warn_min_bytes": 0,
                "host_free_hard_ratio": 0,
                "host_free_hard_min_bytes": 0,
                "reserve_bytes": 0,
            }
        )
    )
    return path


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
        policy_path=_permissive_policy(tmp_path),
        post_deploy_maintenance=False,
    )
    assert result["backup"]["integrity"] == "ok"
    assert Path(result["backup"]["destination"]).is_file()
    assert calls[0][:3] == ["docker", "image", "inspect"]
    assert any("config" in command for command in calls)
    assert any(command[-1] == "container-id" for command in calls)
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
            policy_path=_permissive_policy(tmp_path),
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
    state = tmp_path / "state"
    fd = storage_maintenance.acquire_state_lock(state, create=True)
    try:
        with pytest.raises(RuntimeError, match="another deployment"):
            deploy_app.deploy(
                compose=compose,
                db=db,
                backup_dir=backups,
                image="test",
                service="tg-copy",
                state_dir=state,
            )
    finally:
        storage_maintenance.release_state_lock(fd)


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
            policy_path=_permissive_policy(tmp_path),
        )

def _integration_fixture(tmp_path):
    data_dir = tmp_path / "data"
    data_dir.mkdir()
    db = data_dir / "tgcopy.db"
    _seed(db)
    runtime = data_dir / "runtime"
    runtime.mkdir()
    (data_dir / "secret.key").write_text("secret")
    (data_dir / "secret.key").chmod(0o600)
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  tg-copy:\n    image: tg-copy:new\n")
    docker = _deploy_docker(
        images={
            "old-id": _image(["tg-copy:old"], created="2026-12-20T00:00:00Z"),
            "new-id": _image(
                ["tg-copy:new"],
                created="2026-12-24T00:00:00Z",
                labels={
                    "org.opencontainers.image.title": "tg-copy",
                    "org.opencontainers.image.version": "0.1.52",
                    "org.opencontainers.image.revision": "newrev",
                },
            ),
        },
        containers=[
            {
                "id": "container-id",
                "image_id": "old-id",
                "image_ref": "tg-copy:old",
                "labels": {
                    "org.opencontainers.image.title": "tg-copy",
                    "org.opencontainers.image.version": "0.1.51",
                    "org.opencontainers.image.revision": "oldrev",
                },
            }
        ],
        compose_images=["tg-copy:new"],
        current="container-id",
    )
    return db, data_dir, runtime, compose, docker


def test_deploy_writes_manifest_state_and_runs_post_deploy_maintenance(tmp_path, monkeypatch):
    db, data_dir, runtime, compose, docker = _integration_fixture(tmp_path)
    calls: list[list[str]] = []
    monkeypatch.setattr(deploy_app, "_run", _fake_run(calls, images="tg-copy:new"))
    monkeypatch.setattr(deploy_app, "_RunDocker", lambda *, dry_run: docker)

    result = deploy_app.deploy(
        compose=compose,
        db=db,
        backup_dir=data_dir / "backups",
        image="tg-copy:new",
        service="tg-copy",
        expected_revision="0010",
        policy_path=_permissive_policy(tmp_path),
    )
    assert result["health"] == "running healthy"
    assert result["admission"]["image_bytes"] == 1_000_000
    assert result["maintenance"]["ok"] is True
    assert result["maintenance"]["status"] == "normal"

    manifest_path = Path(result["backup"]["destination"]).with_name(
        Path(result["backup"]["destination"]).name + ".manifest.json"
    )
    manifest = json.loads(manifest_path.read_text())
    assert manifest["deployment_status"] == "deployed"
    assert manifest["new_image_id"] == "new-id"
    assert manifest["rollback_image_id"] == "old-id"
    assert manifest["secret_key_present"] is True
    assert manifest["secret_key_mode"] == "0600"

    state_dir = compose.parent / "state"
    state = json.loads((state_dir / "storage-state.json").read_text())
    assert state["current"]["image_id"] == "new-id"
    assert state["rollback"]["image_id"] == "old-id"
    assert (state_dir / "storage-status.json").is_file()
    assert (state_dir / "storage-audit.json").is_file()
    assert not any(call[:2] == ["image", "rm"] for call in docker.calls)
    assert any("up" in call for call in calls)


def test_failed_deploy_marks_manifest_failed_without_success_state(tmp_path, monkeypatch):
    db, data_dir, runtime, compose, docker = _integration_fixture(tmp_path)
    calls: list[list[str]] = []
    monkeypatch.setattr(
        deploy_app, "_run", _fake_run(calls, images="tg-copy:new", health="exited none")
    )
    monkeypatch.setattr(deploy_app, "_RunDocker", lambda *, dry_run: docker)
    with pytest.raises(RuntimeError, match="stopped during startup"):
        deploy_app.deploy(
            compose=compose,
            db=db,
            backup_dir=data_dir / "backups",
            image="tg-copy:new",
            service="tg-copy",
            expected_revision="0010",
            health_timeout=1,
            policy_path=_permissive_policy(tmp_path),
        )
    manifests = list((data_dir / "backups").glob("*.manifest.json"))
    assert len(manifests) == 1
    manifest = json.loads(manifests[0].read_text())
    assert manifest["deployment_status"] == "failed"
    assert manifest["deployed_at"] is None
    state_dir = compose.parent / "state"
    assert not (state_dir / "storage-state.json").exists()
    assert not (state_dir / "storage-status.json").exists()
    assert not any(call[:2] == ["image", "rm"] for call in docker.calls)


def test_deploy_admission_refusal_blocks_backup_and_update(tmp_path, monkeypatch):
    db, data_dir, runtime, compose, docker = _integration_fixture(tmp_path)
    calls: list[list[str]] = []
    monkeypatch.setattr(deploy_app, "_run", _fake_run(calls, images="tg-copy:new"))
    monkeypatch.setattr(deploy_app, "_RunDocker", lambda *, dry_run: docker)
    policy = tmp_path / "strict.json"
    policy.write_text(
        json.dumps(
            {
                "host_free_warn_ratio": 0,
                "host_free_warn_min_bytes": 0,
                "host_free_hard_ratio": 0,
                "host_free_hard_min_bytes": 10**18,
            }
        )
    )
    with pytest.raises(storage_maintenance.StorageError, match="disk admission refused"):
        deploy_app.deploy(
            compose=compose,
            db=db,
            backup_dir=data_dir / "backups",
            image="tg-copy:new",
            service="tg-copy",
            policy_path=policy,
        )
    assert not (data_dir / "backups").exists() or not list((data_dir / "backups").glob("*.db"))
    assert not any("up" in call for call in calls)
