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
from test_ops_storage_maintenance import SECRET, FakeDocker, _image, _write_secret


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
        create table accounts(id integer primary key, session_enc text);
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
        if command[:2] == ["docker", "inspect"]:
            return _completed(
                command,
                '[{"Id":"container-id","Image":"sha256:' + "p" * 64 + '",'
                '"Config":{"Image":"tg-copy:old","Labels":'
                '{"org.opencontainers.image.title":"tg-copy","org.opencontainers.image.revision":"oldrev",'
                '"org.opencontainers.image.version":"0.1.51"}},'
                '"State":{"Status":"running","Health":{"Status":"healthy"}}}]',
            )
        return _completed(command)

    return run


class _DeployFakeDocker(FakeDocker):
    """FakeDocker that also models `compose up` switching the container image."""

    def run_result(self, args, *, timeout: float = 30.0):
        if args and args[0] == "compose" and "up" in args:
            self.calls.append(list(args))
            if self.compose_images and self.current:
                ref = self.compose_images[0]
                image_id = self._resolve(ref)
                for container in self.containers:
                    if container["id"] == self.current and image_id:
                        container["image_id"] = image_id
                        container["image_ref"] = ref
                        container["labels"] = {
                            **dict(self.images[image_id]["labels"]),
                            **_COMPOSE_LABELS,
                        }
            return 0, "", ""
        return super().run_result(args, timeout=timeout)


_COMPOSE_LABELS = {
    "com.docker.compose.project": "tg-copy",
    "com.docker.compose.service": "tg-copy",
}


def _tick_db(db: Path, name: str) -> None:
    """Simulate a live service writing to its database."""
    conn = sqlite3.connect(db)
    try:
        conn.execute("create table if not exists _deploy_ticks(name text)")
        conn.execute("insert into _deploy_ticks(name) values (?)", (name,))
        conn.commit()
    finally:
        conn.close()


def _deploy_run_switching_container(calls, docker, image="tg-copy:new", db=None, **kwargs):
    """_fake_run wrapper: `compose up` restarts the container on the new image.

    Docker Compose keeps its project/service labels across a recreate; a live
    service also keeps writing to its database after the restart, so the
    post-deploy backup sees different bytes than the pre-deploy one.
    """
    base = _fake_run(calls, **kwargs)

    def run(command, *, dry_run=False):
        result = base(command, dry_run=dry_run)
        if "up" in command and docker.containers:
            image_id = docker._resolve(image)
            for container in docker.containers:
                if container["id"] == docker.current and image_id:
                    container["image_id"] = image_id
                    container["image_ref"] = image
                    container["labels"] = {
                        **dict(docker.images[image_id]["labels"]),
                        **_COMPOSE_LABELS,
                    }
            if db is not None:
                _tick_db(db, "compose-up")
        return result

    return run


def _deploy_docker(*, images=None, containers=None, compose_images=None, current=None, refuse_remove=()):
    return _DeployFakeDocker(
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
    _write_secret(data_dir, db, secret=SECRET)
    from datetime import datetime, timezone

    (runtime / "library-cache-status.json").write_text(
        json.dumps(
            {
                "schema": "tgcopy-cache-governance-1",
                "generated_at": datetime.now(timezone.utc).isoformat(),
                "mode": "enforce",
                "high_watermark_bytes": 2 * 1024**3,
                "low_watermark_bytes": 1610612736,
                "bytes": 0,
                "chunks": 0,
                "active_leases": 0,
                "pinned_bytes": 0,
                "ttl_seconds": 1209600,
                "bypasses": 0,
                "bypass_reasons": {},
                "last_action": "none",
                "skip_reason": "",
            }
        )
    )
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  tg-copy:\n    image: tg-copy:new\n")
    old_id = "sha256:" + "c" * 64
    new_id = "sha256:" + "d" * 64
    docker = _deploy_docker(
        images={
            old_id: _image(
                ["tg-copy:old"],
                created="2026-12-20T00:00:00Z",
                labels={
                    "org.opencontainers.image.title": "tg-copy",
                    "org.opencontainers.image.version": "0.1.51",
                    "org.opencontainers.image.revision": "oldrev",
                },
            ),
            new_id: _image(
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
                "image_id": old_id,
                "image_ref": "tg-copy:old",
                "labels": {
                    "org.opencontainers.image.title": "tg-copy",
                    "org.opencontainers.image.version": "0.1.51",
                    "org.opencontainers.image.revision": "oldrev",
                    **_COMPOSE_LABELS,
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
    monkeypatch.setattr(
        deploy_app,
        "_run",
        _deploy_run_switching_container(calls, docker, db=db, images="tg-copy:new"),
    )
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
    assert manifest["new_image_id"] == "sha256:" + "d" * 64
    assert manifest["rollback_image_id"] == "sha256:" + "c" * 64
    assert manifest["secret_key_present"] is True
    assert manifest["secret_key_mode"] == "0600"

    state_dir = compose.parent / "state"
    state = json.loads((state_dir / "storage-state.json").read_text())
    assert state["current"]["image_id"] == "sha256:" + "d" * 64
    assert state["rollback"]["image_id"] == "sha256:" + "c" * 64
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
