from __future__ import annotations

import base64
import hashlib
import json
import os
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ops"))
import storage_maintenance as sm

SECRET = "0123456789abcdef" * 6  # test-only example key: 96 hex chars, same format as data/secret.key
IMG_CUR = "sha256:" + "c" * 64
IMG_RB = "sha256:" + "b" * 64
IMG_OLD1 = "sha256:" + "1" * 64
IMG_OLD2 = "sha256:" + "2" * 64
IMG_OLD3 = "sha256:" + "3" * 64


def _seed(path: Path, *, revision: str = "0019") -> None:
    db = sqlite3.connect(path)
    db.executescript(
        """
        create table alembic_version(version_num text primary key);
        create table library_files(id integer primary key);
        insert into library_files values (1);
        create table library_parts(id integer primary key);
        insert into library_parts values (1);
        create table library_jobs(id integer primary key, status text);
        create table accounts(id integer primary key, session_enc text);
        """
    )
    db.execute("insert into alembic_version values (?)", (revision,))
    db.commit()
    db.close()


def _token(secret: str) -> str:
    from cryptography.fernet import Fernet

    key = base64.urlsafe_b64encode(hashlib.sha256(secret.encode()).digest())
    return Fernet(key).encrypt(b"session").decode()


def _write_secret(data_dir: Path, db: Path, secret: str = SECRET, mode: int = 0o600) -> None:
    (data_dir / "secret.key").write_text(secret)
    os.chmod(data_dir / "secret.key", mode)
    conn = sqlite3.connect(db)
    conn.execute("delete from accounts")
    conn.execute("insert into accounts(session_enc) values (?)", (_token(secret),))
    conn.commit()
    conn.close()


def _labels(version: str = "0.1.52", revision: str = "abc123") -> dict[str, str]:
    return {
        "org.opencontainers.image.title": "tg-copy",
        "org.opencontainers.image.version": version,
        "org.opencontainers.image.revision": revision,
    }


def _image(tags, *, size=1_000_000, unique=100_000, shared=50_000, created="2026-12-20T00:00:00Z", labels=None):
    return {
        "tags": list(tags),
        "size": size,
        "unique": unique,
        "shared": shared,
        "created": created,
        "labels": _labels() if labels is None else labels,
    }


class FakeDocker:
    def __init__(
        self,
        *,
        images=None,
        containers=None,
        compose_images=None,
        current=None,
        refuse_remove=(),
        log_config=None,
        log_path="",
    ):
        self.images = images or {}
        self.containers = containers or []
        self.compose_images = compose_images or []
        self.current = current
        self.refuse_remove = set(refuse_remove)
        self.log_config = log_config or {
            "Type": "json-file",
            "Config": {"max-size": "10m", "max-file": "3"},
        }
        self.log_path = log_path
        self.calls: list[list[str]] = []

    def _resolve(self, ref: str) -> str | None:
        if ref in self.images:
            return ref
        for image_id, info in self.images.items():
            if ref in info["tags"]:
                return image_id
        return None

    def _image_payload(self, image_id: str) -> dict:
        info = self.images[image_id]
        return {
            "Id": image_id,
            "Size": info["size"],
            "Created": info["created"],
            "RepoTags": info["tags"] or None,
            "Config": {"Labels": info["labels"]},
        }

    def _container_payload(self, container_id: str) -> dict:
        item = next(c for c in self.containers if c["id"] == container_id)
        return {
            "Id": item["id"],
            "Name": "/" + item.get("name", item["id"]),
            "Image": item["image_id"],
            "Config": {
                "Image": item.get("image_ref", ""),
                "Labels": (
                    item["labels"]
                    if "labels" in item
                    else {
                        "com.docker.compose.project": "tg-copy",
                        "com.docker.compose.service": "tg-copy",
                    }
                ),
            },
            "State": {
                "Status": item.get("state", "running"),
                "Health": {"Status": item.get("health", "healthy")},
            },
            "HostConfig": {"LogConfig": item.get("log_config", self.log_config)},
            "LogPath": item.get("log_path", self.log_path),
        }

    def run_result(self, args, *, timeout: float = 30.0):
        self.calls.append(list(args))
        if args[:2] == ["system", "df"]:
            rows = []
            for image_id, info in self.images.items():
                rows.append(
                    {
                        "ID": image_id,
                        "Repository": info["tags"][0].split(":")[0] if info["tags"] else "<none>",
                        "Tag": info["tags"][0].split(":")[1] if info["tags"] else "<none>",
                        "UniqueSize": f"{info['unique']}B",
                        "SharedSize": f"{info['shared']}B",
                        "VirtualSize": f"{info['size']}B",
                        "Size": f"{info['size']}B",
                    }
                )
            return 0, json.dumps({"Images": rows}), ""
        if args[:2] == ["image", "ls"]:
            lines = []
            for image_id, info in self.images.items():
                for tag in info["tags"]:
                    repo, _, version = tag.partition(":")
                    lines.append(
                        json.dumps(
                            {
                                "ID": image_id,
                                "Repository": repo,
                                "Tag": version,
                                "Size": f"{info['size']}B",
                            }
                        )
                    )
            return 0, "\n".join(lines), ""
        if args[:2] == ["image", "inspect"]:
            payload = []
            for ref in args[2:]:
                image_id = self._resolve(ref)
                if image_id:
                    payload.append(self._image_payload(image_id))
            if not payload:
                return 1, "", "no such image"
            return 0, json.dumps(payload), ""
        if args[:2] == ["ps", "-aq"]:
            return 0, "\n".join(c["id"] for c in self.containers), ""
        if args and args[0] == "inspect":
            payload = []
            for ref in args[1:]:
                found = next((c for c in self.containers if c["id"] == ref), None)
                if found:
                    payload.append(self._container_payload(found["id"]))
            if not payload:
                return 1, "", "no such container"
            return 0, json.dumps(payload), ""
        if args[:2] == ["image", "rm"]:
            image_id = args[2]
            if image_id in self.refuse_remove:
                return 1, "", "conflict: image is being used"
            if image_id in self.images:
                del self.images[image_id]
                return 0, "Deleted: " + image_id, ""
            return 1, "", "no such image"
        if args[0] == "compose":
            if "config" in args and "--images" in args:
                return 0, "\n".join(self.compose_images) + ("\n" if self.compose_images else ""), ""
            if "ps" in args and "-q" in args:
                return 0, (self.current or "") + ("\n" if self.current else ""), ""
        return 1, "", f"unsupported: {args}"

    def run(self, args, *, timeout: float = 30.0) -> str:
        rc, stdout, stderr = self.run_result(args, timeout=timeout)
        if rc != 0:
            raise sm.DockerError(f"docker {args[0]} failed rc={rc}: {stderr[:200]}")
        return stdout


def _policy(**overrides) -> sm.Policy:
    defaults = {
        "host_free_warn_ratio": 0.0,
        "host_free_warn_min_bytes": 0,
        "host_free_hard_ratio": 0.0,
        "host_free_hard_min_bytes": 0,
        "reserve_bytes": 0,
        "backup_min_restore_sets": 0,
    }
    defaults.update(overrides)
    return sm.Policy(**defaults)


def _base(tmp_path: Path):
    data_dir = tmp_path / "data"
    backup_dir = data_dir / "backups"
    runtime = data_dir / "runtime"
    runtime.mkdir(parents=True)
    (tmp_path / "state").mkdir(mode=0o750)
    backup_dir.mkdir(parents=True)
    db = data_dir / "tgcopy.db"
    _seed(db)
    _write_secret(data_dir, db)
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  tg-copy:\n    image: tg-copy:new\n")
    return db, data_dir, backup_dir, runtime, compose


def _write_backup(
    backup_dir: Path,
    db: Path,
    name: str,
    *,
    created: str,
    status: str = "verified",
    revision: str = "0019",
    pinned: bool = False,
    manual: bool = False,
    migration: bool = False,
    sha_override: str | None = None,
    bytes_override: int | None = None,
    image_id: str = IMG_CUR,
    write_manifest: bool = True,
    source: str = "maintenance",
    complete: bool = False,
    secret: str = SECRET,
    drill: bool = False,
):
    destination = backup_dir / name
    result = sm.backup_sqlite.backup(db, destination)
    # A live production database changes between backups, so two real
    # snapshots have different bytes. Static fixtures would otherwise produce
    # identical database digests for every snapshot, which (correctly) count
    # as a single recovery point. Add a per-backup marker row so fixtures that
    # intend independent restore points actually have distinct content.
    marker = sqlite3.connect(destination)
    try:
        marker.execute("create table if not exists _backup_marker(name text primary key)")
        marker.execute("insert or replace into _backup_marker(name) values (?)", (name,))
        marker.commit()
    finally:
        marker.close()
    result["bytes"] = destination.stat().st_size
    result["sha256"] = sm._sha256(destination)
    if not write_manifest:
        return destination, None
    sha = sha_override or result["sha256"]
    manifest = {
        "schema": sm.MANIFEST_SCHEMA,
        "restore_set_id": "rs-" + hashlib.sha256(f"{sha}:{image_id}".encode()).hexdigest()[:20],
        "policy_version": sm.POLICY_VERSION,
        "backup_file": name,
        "created_at": created,
        "verified_at": created,
        "bytes": bytes_override if bytes_override is not None else result["bytes"],
        "sha256": sha,
        "integrity": "ok",
        "revision": revision,
        "files": result["files"],
        "parts": result["parts"],
        "jobs": result["jobs"],
        "cleanups": result["cleanups"],
        "source": source,
        "deployment_status": status,
        "deployed_at": None,
        "source_deployment": {
            "image_id": image_id,
            "image_ref": "tg-copy:cur",
            "version": "0.1.52",
            "revision": "abc123",
            "title": "tg-copy",
        },
        "target_rollback": {
            "image_id": IMG_RB,
            "image_ref": "tg-copy:rb",
            "version": "0.1.52",
            "revision": "abc123",
            "title": "tg-copy",
        },
        "source_image_id": image_id,
        "source_image_ref": "tg-copy:cur",
        "source_version": "0.1.52",
        "rollback_image_id": IMG_RB,
        "rollback_image_ref": "tg-copy:rb",
        "rollback_compose_ref": "tg-copy:rb",
        "compose_binding": {
            "service": "tg-copy",
            "image_id": image_id,
            "compose_sha256": "",
            "image_pinned": False,
        },
        "image_availability": {"mode": "local_immutable_id", "image_id": image_id},
        "restore_drill": {
            "status": "not_drilled",
            "at": None,
            "producer": "",
            "policy_version": sm.POLICY_VERSION,
        },
        "secret_key_present": False,
        "secret_key_mode": None,
        "migration_checkpoint": migration,
        "pinned": pinned,
        "manual": manual,
        "restore_copy_schema": "tgcopy-restore-copy-2",
    }
    if drill:
        manifest["restore_drill"] = {
            "status": "drilled",
            "at": created,
            "producer": "pytest",
            "policy_version": sm.POLICY_VERSION,
        }
    if complete:
        secret_copy = destination.with_name(destination.name + ".secret.key")
        compose_copy = destination.with_name(destination.name + ".compose.yml")
        secret_copy.write_text(secret)
        compose_copy.write_text(f'services:\n  tg-copy:\n    image: "{image_id}"\n')
        os.chmod(secret_copy, 0o600)
        os.chmod(compose_copy, 0o600)
        compose_sha = sm._sha256(compose_copy)
        manifest.update(
            {
                "secret_copy_file": secret_copy.name,
                "secret_copy_bytes": secret_copy.stat().st_size,
                "secret_copy_sha256": sm._sha256(secret_copy),
                "compose_copy_file": compose_copy.name,
                "compose_copy_bytes": compose_copy.stat().st_size,
                "compose_copy_sha256": compose_sha,
            }
        )
        manifest["compose_binding"]["compose_sha256"] = compose_sha
        manifest["compose_binding"]["image_pinned"] = True
    sm.write_manifest(destination, manifest)
    return destination, manifest


def _state_doc(current: str = IMG_CUR, rollback: str = IMG_RB) -> dict:
    return {
        "schema": sm.STATE_SCHEMA,
        "current": {
            "image_id": current,
            "image_ref": "tg-copy:cur",
            "version": "0.1.52",
            "revision": "abc123",
            "title": "tg-copy",
        },
        "rollback": {
            "image_id": rollback,
            "image_ref": "tg-copy:rb",
            "version": "0.1.52",
            "revision": "abc123",
            "title": "tg-copy",
        },
    }


def _write_material_state(compose: Path, **kw) -> None:
    sm._write_state(compose.parent / "state" / "storage-state.json", _state_doc(**kw))


def _material_docker(*, extra=None, current: str = IMG_CUR, refuse_remove=()):
    images = {
        IMG_CUR: _image(["tg-copy:cur"], created="2026-12-24T00:00:00Z"),
        IMG_RB: _image(["tg-copy:rb"], created="2026-12-23T00:00:00Z"),
    }
    if extra:
        images.update(extra)
    return FakeDocker(
        images=images,
        containers=[{"id": "c1", "image_id": current, "image_ref": "tg-copy:cur"}],
        current="c1",
        compose_images=["tg-copy:cur"],
        refuse_remove=refuse_remove,
    )


def _material_env(tmp_path: Path, *, extra_images=None, refuse_remove=()):
    db, data_dir, backup_dir, runtime, compose = _base(tmp_path)
    _write_material_state(compose)
    docker = _material_docker(extra=extra_images, refuse_remove=refuse_remove)
    return db, data_dir, backup_dir, runtime, compose, docker


def _run(docker, db, data_dir, backup_dir, compose, *, apply=False, policy=None, mode="manual"):
    return sm.run_maintenance(
        compose=compose,
        db=db,
        backup_dir=backup_dir,
        data_dir=data_dir,
        mode=mode,
        apply=apply,
        service="tg-copy",
        policy=policy or _policy(),
        docker=docker,
        state_dir=compose.parent / "state",
    )


def test_policy_defaults_and_unknown_keys(tmp_path):
    policy = sm.Policy()
    assert policy.images_keep == 2
    assert policy.backup_keep == 3
    assert policy.backup_min_restore_sets == 2
    assert policy.log_max_size == "10m"
    assert policy.log_max_file == 3
    assert sm.parse_size("10m") == 10 * 1024 * 1024
    assert sm.parse_size("2g") == 2 * 1024**3
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"images_keep": 4}))
    assert sm.Policy.load(path).images_keep == 4
    path.write_text(json.dumps({"bogus": 1}))
    with pytest.raises(sm.StorageError, match="unknown policy keys"):
        sm.Policy.load(path)


def test_dry_run_is_read_only(tmp_path):
    db, data_dir, backup_dir, runtime, compose = _base(tmp_path)
    _write_backup(backup_dir, db, "tgcopy-a.db", created="2026-12-20T00:00:00Z")
    docker = FakeDocker(images={"cur": _image(["tg-copy:cur"])}, current=None)
    result = _run(docker, db, data_dir, backup_dir, compose, apply=False, policy=_policy(backup_min_restore_sets=2))
    assert result["ok"] is True and result["apply"] is False
    # The fixture is a DB-only backup: it is verified, but not a complete
    # restore set (no secret/compose copy or rollback image), so the plan needs
    # the full minimum of two new sets.
    assert result["plan"]["create_restore_sets"] == 2
    state = compose.parent / "state"
    assert not (state / "storage-status.json").exists()
    assert not (state / "storage-audit.json").exists()
    assert not any(call[:2] == ["image", "rm"] for call in docker.calls)


def test_classify_images_protects_current_rollback_pinned_and_removes_oldest(tmp_path):
    images = {
        IMG_CUR: _image(["tg-copy:cur"], created="2026-12-24T00:00:00Z"),
        IMG_RB: _image(["tg-copy:rb"], created="2026-12-23T00:00:00Z"),
        IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z"),
        IMG_OLD2: _image(["tg-copy:old2"], created="2026-12-11T00:00:00Z"),
    }
    docker = FakeDocker(
        images=images,
        containers=[{"id": "c1", "image_id": IMG_CUR, "image_ref": "tg-copy:cur"}],
        current="c1",
        compose_images=["tg-copy:cur"],
    )
    state = {
        "schema": sm.STATE_SCHEMA,
        "current": {
            "image_id": IMG_CUR, "image_ref": "tg-copy:cur", "version": "0.1.52",
            "revision": "abc123", "title": "tg-copy",
        },
        "rollback": {
            "image_id": IMG_RB, "image_ref": "tg-copy:rb", "version": "0.1.52",
            "revision": "abc123", "title": "tg-copy",
        },
    }
    compose = tmp_path / "compose.yml"
    compose.write_text("services:\n  tg-copy:\n    image: tg-copy:cur\n")
    inv = sm.inspect_docker(docker, compose, "tg-copy")
    plan = sm.classify_images(inv, state, _policy(images_keep=2))
    assert set(plan["remove"]) == {IMG_OLD1, IMG_OLD2}
    assert "current_container" in plan["protected"][IMG_CUR]
    assert "verified_rollback" in plan["protected"][IMG_RB]


def test_image_identity_foreign_tags_and_unverified_rollback_are_protected(tmp_path):
    compose = tmp_path / "docker-compose.yml"
    compose.write_text("services:\n  tg-copy:\n    image: tg-copy:cur\n")
    bad_labels = {"org.opencontainers.image.title": "other"}
    images = {
        IMG_CUR: _image(["tg-copy:cur"], created="2026-12-24T00:00:00Z"),
        IMG_RB: _image(["tg-copy:rb"], created="2026-12-23T00:00:00Z"),
        IMG_OLD1: _image(["tg-copy:new"], created="2026-12-23T00:00:00Z"),
        IMG_OLD2: _image(["tg-copy:old"], created="2026-12-20T00:00:00Z"),
        IMG_OLD3: _image(["tg-copy:bad"], labels=bad_labels, created="2026-12-01T00:00:00Z"),
        "sha256:" + "4" * 64: _image(["tg-copy:foreign", "other:1"], created="2026-12-01T00:00:00Z"),
    }
    foreign = "sha256:" + "4" * 64
    docker = FakeDocker(
        images=images,
        containers=[{"id": "c1", "image_id": IMG_CUR, "image_ref": "tg-copy:cur"}],
        current="c1",
        compose_images=["tg-copy:cur"],
    )
    inv = sm.inspect_docker(docker, compose, "tg-copy")
    # Empty ledger: fail closed, nothing may be removed.
    empty = sm.classify_images(inv, {}, _policy(images_keep=2))
    assert empty["remove"] == []
    assert empty["delete_allowed"] is False
    assert "ledger_current_missing" in empty["ledger_issues"]
    assert "unknown_identity" in empty["protected"][IMG_OLD3]
    assert "foreign_tag" in empty["protected"][foreign]
    assert any("unverified_rollback" in reasons for reasons in empty["protected"].values())
    # A valid ledger with a verified rollback allows removing only old images.
    state = {
        "schema": sm.STATE_SCHEMA,
        "current": {
            "image_id": IMG_CUR, "image_ref": "tg-copy:cur", "version": "0.1.52",
            "revision": "abc123", "title": "tg-copy",
        },
        "rollback": {
            "image_id": IMG_RB, "image_ref": "tg-copy:rb", "version": "0.1.52",
            "revision": "abc123", "title": "tg-copy",
        },
    }
    plan = sm.classify_images(inv, state, _policy(images_keep=2))
    assert set(plan["remove"]) == {IMG_OLD1, IMG_OLD2}
    assert plan["delete_allowed"] is True
    assert "unknown_identity" in plan["protected"][IMG_OLD3]
    assert "foreign_tag" in plan["protected"][foreign]


def test_status_counts_same_image_id_once_and_shared_layers_not_double_counted(tmp_path):
    db, data_dir, backup_dir, runtime, compose = _base(tmp_path)
    images = {
        "cur": _image(["tg-copy:a", "tg-copy:b"], unique=111, shared=222, size=333),
    }
    docker = FakeDocker(
        images=images,
        containers=[{"id": "c1", "image_id": "cur", "image_ref": "tg-copy:a"}],
        current="c1",
        compose_images=["tg-copy:a"],
    )
    result = _run(docker, db, data_dir, backup_dir, compose, apply=False)
    status = result["status"]
    assert status["managed"]["images"]["count"] == 1
    assert status["managed"]["images"]["unique_bytes"] == 111
    assert status["managed"]["images"]["virtual_bytes"] == 333
    assert status["managed"]["total_bytes"] >= 111


def test_backup_retention_removes_only_old_unprotected_verified_set(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    for day in range(1, 5):
        _write_backup(
            backup_dir, db, f"tgcopy-2026120{day}-000000.db",
            created=f"2026-12-0{day}T00:00:00Z", complete=True,
        )
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True)
    assert result["ok"] is True
    # Daily RPO creates one fresh set first; retention then keeps the newest
    # three verified sets and removes the two oldest.
    assert result["summary"]["created_backup_sets"] == 1
    assert result["summary"]["removed_backup_sets"] == 2
    assert not (backup_dir / "tgcopy-20261201-000000.db").exists()
    assert not (backup_dir / "tgcopy-20261201-000000.db.manifest.json").exists()
    assert not (backup_dir / "tgcopy-20261202-000000.db").exists()
    assert (backup_dir / "tgcopy-20261203-000000.db").exists()
    assert (backup_dir / "tgcopy-20261204-000000.db").exists()
    state = compose.parent / "state"
    status = json.loads((state / "storage-status.json").read_text())
    assert status["managed"]["backups"]["verified_sets"] == 3
    audit = json.loads((state / "storage-audit.json").read_text())
    assert audit["last"]["removed_backup_sets"] == 2


def test_legacy_and_incomplete_backups_are_never_removed(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    legacy, _ = _write_backup(backup_dir, db, "tgcopy-legacy.db", created="2026-12-01T00:00:00Z", write_manifest=False)
    pending, _ = _write_backup(
        backup_dir, db, "tgcopy-pending.db", created="2026-12-02T00:00:00Z", status="pending"
    )
    corrupt, _ = _write_backup(
        backup_dir, db, "tgcopy-corrupt.db", created="2026-12-03T00:00:00Z", sha_override="0" * 64
    )
    for day in range(4, 8):
        _write_backup(
            backup_dir, db, f"tgcopy-2026120{day}-000000.db",
            created=f"2026-12-0{day}T00:00:00Z", complete=True,
        )
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=_policy(backup_soft_bytes=1))
    assert legacy.exists() and pending.exists() and corrupt.exists()
    status = result["status"]
    assert status["managed"]["backups"]["legacy_sets"] == 1
    assert status["managed"]["backups"]["pending_sets"] == 1
    assert status["managed"]["backups"]["invalid_sets"] == 1
    assert status["pending_confirmation"]["legacy_backup_sets"] == 1
    assert "backup_budget_over_budget" in status["reasons"]


def test_pinned_old_backup_is_protected_even_over_budget(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    _write_backup(backup_dir, db, "tgcopy-old-pinned.db", created="2026-12-01T00:00:00Z", pinned=True, complete=True)
    for day in range(2, 5):
        _write_backup(
            backup_dir, db, f"tgcopy-2026120{day}-000000.db",
            created=f"2026-12-0{day}T00:00:00Z", complete=True,
        )
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=_policy(backup_soft_bytes=1))
    assert (backup_dir / "tgcopy-old-pinned.db").exists()
    # The pinned set survives; the non-pinned older day-2 set is removable.
    assert result["summary"]["removed_backup_sets"] == 1
    assert "backup_budget_over_budget" in result["status"]["reasons"]


def test_apply_creates_restore_sets_when_below_minimum(tmp_path, monkeypatch):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    _write_backup(backup_dir, db, "tgcopy-one.db", created="2026-12-20T00:00:00Z")
    real_create = sm.create_backup_set
    ticks = {"n": 0}

    def live_create(**kwargs):
        # A live service keeps writing between snapshots; without new bytes
        # the second copy would not be an independent recovery point.
        ticks["n"] += 1
        conn = sqlite3.connect(db)
        try:
            conn.execute("create table if not exists _live_tick(n integer)")
            conn.execute("insert into _live_tick(n) values (?)", (ticks["n"],))
            conn.commit()
        finally:
            conn.close()
        return real_create(**kwargs)

    monkeypatch.setattr(sm, "create_backup_set", live_create)
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=_policy(backup_min_restore_sets=2))
    assert result["summary"]["created_backup_sets"] == 2
    assert result["summary"]["errors"] == []
    assert result["status"]["managed"]["backups"]["verified_sets"] == 3
    assert result["status"]["managed"]["backups"]["complete_restore_sets"] == 2
    assert (backup_dir / "tgcopy-one.db").exists()
    manifests = list(backup_dir.glob("*.manifest.json"))
    assert len(manifests) == 3
    for manifest_path in manifests:
        manifest = json.loads(manifest_path.read_text())
        assert manifest["schema"] == sm.MANIFEST_SCHEMA
        assert manifest["integrity"] == "ok"


def test_apply_stops_when_new_restore_set_not_independent(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    _write_backup(backup_dir, db, "tgcopy-one.db", created="2026-12-20T00:00:00Z")
    before = {path.name for path in backup_dir.glob("*.db")}
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=_policy(backup_min_restore_sets=2))
    assert result["summary"]["restore_set_not_independent"] is True
    assert "restore_set_not_independent" in result["summary"]["errors"]
    assert result["status"]["managed"]["backups"]["complete_restore_sets"] == 1
    assert result["summary"]["removed_backup_sets"] == 0
    assert result["summary"]["removed_images"] == 0
    assert result["summary"]["outcome"] != "completed"
    # The already existing backup is untouched, and the duplicate copy does
    # not unlock any deletion.
    for name in before:
        assert (backup_dir / name).exists()
    assert "backup_sets_below_minimum" in result["status"]["reasons"]


def test_backup_creation_failure_blocks_removal_and_reports_blocked(tmp_path, monkeypatch):
    db, data_dir, backup_dir, runtime, compose = _base(tmp_path)
    for day in range(1, 5):
        _write_backup(backup_dir, db, f"tgcopy-2026120{day}-000000.db", created=f"2026-12-0{day}T00:00:00Z")

    def fail(**_kwargs):
        raise sm.StorageError("disk full")

    monkeypatch.setattr(sm, "create_backup_set", fail)
    docker = FakeDocker()
    result = _run(
        docker,
        db,
        data_dir,
        backup_dir,
        compose,
        apply=True,
        policy=_policy(backup_keep=5, backup_min_restore_sets=5),
    )
    assert result["ok"] is False
    assert result["summary"]["removed_backup_sets"] == 0
    assert (backup_dir / "tgcopy-20261201-000000.db").exists()
    assert "backup_create_failed" in result["status"]["reasons"]
    assert result["status"]["status"] == "blocked"


def _fresh_stamp() -> str:
    return datetime.now(timezone.utc).isoformat()


def test_image_removal_uses_exact_id_without_force_and_records_refusal(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path,
        extra_images={
            IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z"),
            IMG_OLD2: _image(["tg-copy:old2"], created="2026-12-11T00:00:00Z"),
            IMG_OLD3: _image(["tg-copy:old3"], created="2026-12-12T00:00:00Z"),
        },
        refuse_remove={IMG_OLD3},
    )
    _write_backup(
        backup_dir, db, "tgcopy-cur-000000.db", created=_fresh_stamp(), complete=True, image_id=IMG_CUR
    )
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=_policy(images_keep=2))
    assert result["summary"]["removed_images"] == 2
    assert IMG_OLD1 not in docker.images and IMG_OLD2 not in docker.images and IMG_OLD3 in docker.images
    assert IMG_CUR in docker.images and IMG_RB in docker.images
    remove_calls = [call for call in docker.calls if call[:2] == ["image", "rm"]]
    assert len(remove_calls) == 3
    assert all(len(call) == 3 for call in remove_calls)
    assert any("image_remove_refused" in error for error in result["summary"]["errors"])


def test_status_thresholds_and_warning_reasons(tmp_path, monkeypatch):
    db, data_dir, backup_dir, runtime, compose = _base(tmp_path)
    (data_dir / "secret.key").write_text("secret")
    os.chmod(data_dir / "secret.key", 0o644)
    cache = data_dir / "cache" / "library"
    cache.mkdir(parents=True)
    (cache / "blob").write_bytes(b"x" * 2048)
    _write_backup(backup_dir, db, "tgcopy-one.db", created="2026-12-20T00:00:00Z")
    monkeypatch.setattr(
        sm,
        "_fs_inventory",
        lambda _path: {
            "total_bytes": 100 * sm.GIB,
            "free_bytes": 15 * sm.GIB,
            "used_bytes": 85 * sm.GIB,
            "free_percent": 15.0,
            "inodes_total": 1000,
            "inodes_free": 500,
        },
    )
    docker = FakeDocker(
        images={"cur": _image(["tg-copy:cur"], unique=10)},
        containers=[
            {
                "id": "c1",
                "image_id": "cur",
                "image_ref": "tg-copy:cur",
                "log_config": {"Type": "json-file", "Config": {"max-size": "5m", "max-file": "2"}},
            }
        ],
        current="c1",
    )
    result = _run(
        docker,
        db,
        data_dir,
        backup_dir,
        compose,
        apply=False,
        policy=sm.Policy(
            backup_min_restore_sets=0,
            managed_overhead_soft_bytes=1,
            cache_soft_bytes=1,
            backup_soft_bytes=1,
        ),
    )
    status = result["status"]
    assert status["status"] == "warn"
    assert status["thresholds"]["host_free_warn_bytes"] == 20 * sm.GIB
    assert status["thresholds"]["host_free_hard_bytes"] == 10 * sm.GIB
    for reason in (
        "host_free_below_warn",
        "managed_overhead_over_budget",
        "cache_over_budget",
        "backup_budget_over_budget",
        "log_config_noncompliant",
        "secret_key_mode_weak",
    ):
        assert reason in status["reasons"], reason
    assert status["managed"]["logs"]["compliant"] is False

    monkeypatch.setattr(
        sm,
        "_fs_inventory",
        lambda _path: {
            "total_bytes": 100 * sm.GIB,
            "free_bytes": 5 * sm.GIB,
            "used_bytes": 95 * sm.GIB,
            "free_percent": 5.0,
            "inodes_total": 1000,
            "inodes_free": 100,
        },
    )
    blocked = _run(
        docker, db, data_dir, backup_dir, compose, apply=False, policy=sm.Policy(backup_min_restore_sets=0)
    )
    assert blocked["status"]["status"] == "blocked"
    assert "host_free_below_hard" in blocked["status"]["reasons"]


def test_staging_cleanup_only_removes_old_allowlisted_regular_files(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    _write_backup(
        backup_dir, db, "tgcopy-cur-000000.db", created=_fresh_stamp(), complete=True, image_id=IMG_CUR
    )
    staging = runtime / "staging"
    tmp = runtime / "tmp"
    staging.mkdir()
    tmp.mkdir()
    old = datetime.now(timezone.utc) - timedelta(hours=25)
    recent = datetime.now(timezone.utc)
    for path in (staging / "old.bin", tmp / "old.bin", backup_dir / ".old.tmp", backup_dir / ".new.tmp", staging / "new.bin"):
        path.write_bytes(b"data")
    (backup_dir / "keep.txt").write_bytes(b"keep")
    os.utime(staging / "old.bin", (old.timestamp(), old.timestamp()))
    os.utime(tmp / "old.bin", (old.timestamp(), old.timestamp()))
    os.utime(backup_dir / ".old.tmp", (old.timestamp(), old.timestamp()))
    os.utime(staging / "new.bin", (recent.timestamp(), recent.timestamp()))
    outside = tmp_path / "outside.txt"
    outside.write_bytes(b"outside")
    os.symlink(outside, staging / "link.bin")
    (staging / "old-dir").mkdir()
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True)
    assert result["summary"]["removed_temp_files"] == 3
    assert not (staging / "old.bin").exists()
    assert not (tmp / "old.bin").exists()
    assert not (backup_dir / ".old.tmp").exists()
    assert (backup_dir / ".new.tmp").exists()
    assert (backup_dir / "keep.txt").exists()
    assert (staging / "new.bin").exists()
    assert (staging / "link.bin").is_symlink()
    assert (staging / "old-dir").exists()
    assert outside.exists()


def test_lock_blocks_concurrent_apply(tmp_path):
    db, data_dir, backup_dir, runtime, compose = _base(tmp_path)
    state = compose.parent / "state"
    fd = sm.acquire_state_lock(state, create=True)
    try:
        docker = FakeDocker()
        result = _run(docker, db, data_dir, backup_dir, compose, apply=True)
        assert result["locked"] is True and result["ok"] is False
        assert not (state / "storage-status.json").exists()
    finally:
        sm.release_state_lock(fd)


def test_audit_history_and_status_are_bounded(tmp_path):
    db, data_dir, backup_dir, runtime, compose = _base(tmp_path)
    policy = _policy(audit_max_entries=2, audit_max_bytes=4096, status_max_bytes=64 * 1024)
    docker = FakeDocker()
    for _ in range(4):
        _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=policy)
    state = compose.parent / "state"
    audit = json.loads((state / "storage-audit.json").read_text())
    assert audit["schema"] == sm.AUDIT_SCHEMA
    assert len(audit["history"]) == 2
    assert (state / "storage-audit.json").stat().st_size <= policy.audit_max_bytes
    assert (state / "storage-status.json").stat().st_size <= policy.status_max_bytes
    assert (state / "storage-status.json").stat().st_mode & 0o777 == 0o640


def test_manifest_lifecycle_contains_no_secret_material(tmp_path):
    db, data_dir, backup_dir, runtime, compose = _base(tmp_path)
    (data_dir / "secret.key").write_text("super-secret-value")
    os.chmod(data_dir / "secret.key", 0o600)
    destination = backup_dir / "tgcopy-deploy.db"
    result = sm.backup_sqlite.backup(db, destination)
    previous = {
        "image_id": "old-id",
        "image_ref": "tg-copy:old",
        "version": "0.1.51",
        "revision": "oldrev",
        "state": "running",
        "health": "healthy",
        "title": "tg-copy",
    }
    destination, manifest_path = sm.begin_backup_manifest(
        result, backup_dir=backup_dir, data_dir=data_dir, previous=previous
    )
    pending = json.loads(manifest_path.read_text())
    assert pending["deployment_status"] == "pending"
    assert pending["secret_key_present"] is True
    assert pending["secret_key_mode"] == "0600"
    assert "super-secret-value" not in manifest_path.read_text()
    final = sm.finalize_backup_manifest(
        manifest_path,
        status="deployed",
        new_image={"id": "new-id", "ref": "tg-copy:new", "version": "0.1.52"},
        new_revision="0020",
    )
    assert final["deployment_status"] == "deployed"
    assert final["deployed_at"] is not None
    assert final["migration_checkpoint"] is True
    assert final["new_image_id"] == "new-id"
    assert final["new_image_ref"] == "tg-copy:new"
    assert "super-secret-value" not in manifest_path.read_text()


def test_safe_unlink_refuses_symlink_and_changed_identity(tmp_path):
    directory = tmp_path / "dir"
    directory.mkdir()
    outside = tmp_path / "outside"
    outside.write_text("x")
    os.symlink(outside, directory / "link")
    with pytest.raises(sm.StorageError, match="non-regular"):
        sm._safe_unlink_dir(directory, "link")
    assert outside.exists()
    target = directory / "file"
    target.write_text("abc")
    st = os.lstat(target)
    with pytest.raises(sm.StorageError, match="inode changed"):
        sm._safe_unlink_dir(directory, "file", {"inode": st.st_ino + 1})
    assert target.exists()
    assert sm._safe_unlink_dir(directory, "file", {"inode": st.st_ino, "mtime_ns": st.st_mtime_ns, "bytes": st.st_size})
    assert not target.exists()


def test_begin_backup_manifest_rejects_destination_outside_backup_dir(tmp_path):
    db, data_dir, backup_dir, runtime, compose = _base(tmp_path)
    other = tmp_path / "other"
    other.mkdir()
    destination = other / "tgcopy-x.db"
    result = sm.backup_sqlite.backup(db, destination)
    with pytest.raises(sm.StorageError, match="outside backup_dir"):
        sm.begin_backup_manifest(result, backup_dir=backup_dir, data_dir=data_dir, previous=None)


def test_status_log_max_file_matches_api_snapshot_contract(tmp_path):
    """Regression 067: the host snapshot must validate against the API model."""
    from app.api.schemas import StoragePolicySnapshotOut

    db, data_dir, backup_dir, runtime, compose = _base(tmp_path)
    docker = FakeDocker(
        images={"cur": _image(["tg-copy:cur"])},
        containers=[
            {
                "id": "c1",
                "image_id": "cur",
                "image_ref": "tg-copy:cur",
                "log_config": {"Type": "json-file", "Config": {"max-size": "10m", "max-file": "3"}},
            }
        ],
        current="c1",
    )
    result = _run(docker, db, data_dir, backup_dir, compose, apply=False)
    status = result["status"]
    assert status["managed"]["logs"]["max_file"] == "3"
    validated = StoragePolicySnapshotOut.model_validate(status)
    assert validated.managed.logs.max_file == "3"
    assert validated.managed.logs.compliant is True


def test_policy_rejects_invalid_values(tmp_path):
    for bad in (
        {"images_keep": 0},
        {"backup_keep": 1, "backup_min_restore_sets": 2},
        {"host_free_warn_ratio": float("nan")},
        {"backup_soft_bytes": True},
        {"log_max_size": "10x"},
        {"pinned_images": "abc"},
    ):
        with pytest.raises(sm.StorageError):
            sm.Policy(**bad)
    path = tmp_path / "policy.json"
    path.write_text("[]")
    with pytest.raises(sm.StorageError):
        sm.Policy.load(path)


def test_manifest_claims_do_not_verify_a_non_database_file(tmp_path):
    backup_dir = tmp_path / "backups"
    backup_dir.mkdir()
    fake = backup_dir / "tgcopy-fake.db"
    fake.write_text("not a sqlite database")
    manifest = {
        "schema": sm.MANIFEST_SCHEMA,
        "backup_file": fake.name,
        "created_at": "2026-12-24T00:00:00Z",
        "verified_at": "2026-12-24T00:00:00Z",
        "bytes": fake.stat().st_size,
        "sha256": sm._sha256(fake),
        "integrity": "ok",
        "revision": "0019",
        "files": 1,
        "parts": 1,
        "jobs": 0,
        "source": "maintenance",
        "deployment_status": "verified",
    }
    sm.write_manifest(fake, manifest)
    scanned = sm.scan_backups(backup_dir, _policy())
    item = next(i for i in scanned["sets"] if i["name"] == fake.name)
    assert item["kind"] == "invalid"
    assert item["db_evidence"]["verified"] is False
    assert scanned["verified"] == []


def test_safe_unlink_refuses_hardlinks(tmp_path):
    (tmp_path / "a.db").write_text("x")
    os.link(tmp_path / "a.db", tmp_path / "b.db")
    with pytest.raises(sm.StorageError, match="hardlinked"):
        sm._safe_unlink_dir(tmp_path, "a.db")


def test_corrupt_deployment_state_fails_closed(tmp_path):
    db, data_dir, backup_dir, runtime, compose = _base(tmp_path)
    state = compose.parent / "state"
    (state / "storage-state.json").write_text("{not json")
    os.chmod(state / "storage-state.json", 0o600)
    with pytest.raises(sm.StorageError, match="deployment state"):
        _run(FakeDocker(), db, data_dir, backup_dir, compose, apply=False)


def test_minimum_restore_sets_barrier_protects_oldest_complete_set(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    # Newest three: only one complete restore set; the oldest is complete and
    # would be rotated out by count, but the independent barrier keeps it.
    now = datetime.now(timezone.utc)
    _write_backup(backup_dir, db, "tgcopy-20261204-000000.db", created=now.isoformat(), complete=True)
    _write_backup(backup_dir, db, "tgcopy-20261203-000000.db", created=(now - timedelta(hours=1)).isoformat())
    _write_backup(backup_dir, db, "tgcopy-20261202-000000.db", created=(now - timedelta(hours=2)).isoformat())
    _write_backup(backup_dir, db, "tgcopy-20261201-000000.db", created=(now - timedelta(hours=3)).isoformat(), complete=True)
    result = _run(
        docker,
        db,
        data_dir,
        backup_dir,
        compose,
        apply=False,
        policy=_policy(backup_keep=3, backup_min_restore_sets=2),
    )
    assert result["plan"]["create_restore_sets"] == 0
    assert "tgcopy-20261201-000000.db" in result["plan"]["backup_protected"]
    assert "minimum_restore_sets" in result["plan"]["backup_protected"]["tgcopy-20261201-000000.db"]


def test_create_failure_skips_images_staging_and_backup_removal(tmp_path, monkeypatch):
    db, data_dir, backup_dir, runtime, compose = _base(tmp_path)
    (backup_dir / "crash.db.tmp").write_text("x")
    os.utime(backup_dir / "crash.db.tmp", (1, 1))
    images = {
        "cur": _image(["tg-copy:cur"], created="2026-12-24T00:00:00Z"),
        "old1": _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z"),
        "old2": _image(["tg-copy:old2"], created="2026-12-11T00:00:00Z"),
    }
    docker = FakeDocker(
        images=images,
        containers=[{"id": "c1", "image_id": "cur", "image_ref": "tg-copy:cur"}],
        current="c1",
        compose_images=["tg-copy:cur"],
    )
    _write_backup(backup_dir, db, "tgcopy-20261201-000000.db", created="2026-12-01T00:00:00Z")
    _write_backup(backup_dir, db, "tgcopy-20261202-000000.db", created="2026-12-02T00:00:00Z")
    _write_backup(backup_dir, db, "tgcopy-20261203-000000.db", created="2026-12-03T00:00:00Z")
    _write_backup(backup_dir, db, "tgcopy-20261204-000000.db", created="2026-12-04T00:00:00Z")

    def fail(**_kwargs):
        raise sm.StorageError("disk full")

    monkeypatch.setattr(sm, "create_backup_set", fail)
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True)
    assert result["ok"] is False and result["outcome"] == "blocked"
    assert result["summary"]["removed_images"] == 0
    assert result["summary"]["removed_backup_sets"] == 0
    assert result["summary"]["removed_temp_files"] == 0
    assert set(result["summary"]["skipped_categories"]) == {"backup_removal", "image_removal", "staging_cleanup"}
    assert not any(call[:2] == ["image", "rm"] for call in docker.calls)
    assert (backup_dir / "crash.db.tmp").exists()
    assert (backup_dir / "tgcopy-20261201-000000.db").exists()


def test_reclaimed_bytes_separates_actual_files_from_image_estimate(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path,
        extra_images={IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z")},
    )
    for day in range(1, 5):
        _write_backup(
            backup_dir, db, f"tgcopy-2026120{day}-000000.db",
            created=f"2026-12-0{day}T00:00:00Z", complete=True,
        )
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True)
    assert result["summary"]["removed_images"] == 1
    assert result["summary"]["removed_backup_sets"] == 2
    assert result["summary"]["reclaimed_file_bytes"] > 0
    assert result["summary"]["reclaimed_image_bytes_estimate"] == 100_000
    last = result["status"]["last_run"]
    assert last["reclaimed_file_bytes"] == result["summary"]["reclaimed_file_bytes"]
    assert last["reclaimed_image_bytes_estimate"] == 100_000
    assert "fs_free_delta_bytes" in last
    assert last["outcome"] in ("completed", "partial")
