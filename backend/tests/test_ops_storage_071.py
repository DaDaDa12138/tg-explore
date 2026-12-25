"""Iteration 071 B1/B2/B3: restore-set identity, strict image ledger, fresh deletion gate."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts" / "ops"))
import storage_maintenance as sm
from test_ops_storage_maintenance import (
    IMG_CUR,
    IMG_OLD1,
    IMG_RB,
    FakeDocker,
    _fresh_stamp,
    _image,
    _labels,
    _material_env,
    _policy,
    _run,
    _state_doc,
    _write_backup,
)


def _copy_restore_set(src: Path, name: str) -> Path:
    """Byte-identical copy of a complete host-private restore set under a new name."""
    dst = src.with_name(name)
    shutil.copy2(src, dst)
    manifest = json.loads(sm._manifest_path(src).read_text())
    manifest["backup_file"] = name
    for key in ("secret_copy_file", "compose_copy_file"):
        side = manifest.get(key)
        if not side:
            continue
        new_side = name + side[len(src.name):]
        shutil.copy2(src.with_name(side), src.with_name(new_side))
        manifest[key] = new_side
    sm.write_manifest(dst, manifest)
    return dst


def _record(name: str, digest: str, image: str, *, inode: int, created: str) -> dict:
    return {
        "name": name,
        "sha256": digest,
        "restore_set_id": sm._restore_set_id(digest, image),
        "manifest": {"source_deployment": {"image_id": image}},
        "trusted": True,
        "restore_complete": True,
        "created_at": created,
        "dev": 1,
        "inode": inode,
    }


def test_b1_duplicate_copy_of_same_set_counts_once_but_bytes_are_counted(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path,
        extra_images={IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z")},
    )
    original, _manifest = _write_backup(
        backup_dir, db, "tgcopy-a.db", created=_fresh_stamp(), complete=True
    )
    _copy_restore_set(original, "tgcopy-a-copy.db")

    policy = _policy(images_keep=2, backup_min_restore_sets=2)
    scan = sm.scan_backups(backup_dir, policy, docker=docker, service="tg-copy")
    assert sorted(item["name"] for item in scan["verified"]) == [
        "tgcopy-a-copy.db",
        "tgcopy-a.db",
    ]
    assert all(item["restore_complete"] for item in scan["verified"])
    unique, conflicts = sm._validated_restore_records(scan["verified"])
    assert [item["name"] for item in unique] == ["tgcopy-a.db"]
    assert conflicts == {}
    _all, sets, _images = sm._restore_set_facts(scan, None)
    assert len(sets) == 1
    # Both physical files still occupy disk and must be accounted for.
    assert scan["managed_bytes"] == 2 * original.stat().st_size

    result = _run(docker, db, data_dir, backup_dir, compose, apply=False, policy=policy)
    assert result["plan"]["remove_images"] == []
    assert result["status"]["managed"]["backups"]["complete_restore_sets"] == 1
    assert result["status"]["managed"]["backups"]["total_bytes"] == scan["managed_bytes"]
    assert "backup_sets_below_minimum" in result["status"]["reasons"]


def test_b1_same_digest_or_same_physical_file_is_one_recovery_point():
    digest = "a" * 64
    other = "b" * 64
    records = [
        _record("tgcopy-a.db", digest, IMG_CUR, inode=11, created="2026-12-25T00:00:03Z"),
        _record("tgcopy-b.db", digest, IMG_RB, inode=12, created="2026-12-25T00:00:02Z"),
        _record("tgcopy-c.db", other, IMG_CUR, inode=11, created="2026-12-25T00:00:01Z"),
    ]
    unique, conflicts = sm._validated_restore_records(records)
    assert [item["name"] for item in unique] == ["tgcopy-a.db"]
    assert conflicts == {}


def test_b1_conflicting_claimed_identity_blocks_all_deletion(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path,
        extra_images={IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z")},
    )
    first, _ = _write_backup(backup_dir, db, "tgcopy-a.db", created=_fresh_stamp(), complete=True)
    _write_backup(backup_dir, db, "tgcopy-b.db", created=_fresh_stamp(), complete=True)
    forged, _ = _write_backup(backup_dir, db, "tgcopy-c.db", created=_fresh_stamp(), complete=True)
    manifest_path = sm._manifest_path(forged)
    manifest = json.loads(manifest_path.read_text())
    manifest["restore_set_id"] = sm._restore_set_id(sm._sha256(first), IMG_CUR)
    manifest_path.write_text(json.dumps(manifest))

    result = _run(
        docker, db, data_dir, backup_dir, compose, apply=True,
        policy=_policy(images_keep=2, backup_min_restore_sets=2),
    )
    assert result["summary"]["removed_images"] == 0
    assert result["summary"]["removed_backup_sets"] == 0
    assert result["summary"]["removed_temp_files"] == 0
    assert not any(call[:2] == ["image", "rm"] for call in docker.calls)
    assert forged.exists()
    assert "restore_set_identity_conflict" in result["summary"]["errors"]


def test_b2_current_container_must_be_healthy_and_compose_owned(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path,
        extra_images={IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z")},
    )
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    state = _state_doc()
    policy = _policy(images_keep=2, backup_min_restore_sets=2)

    docker.containers[0]["health"] = "none"
    plan = sm.classify_images(sm.inspect_docker(docker, compose, "tg-copy"), state, policy)
    assert plan["delete_allowed"] is False
    assert "current_container_healthcheck_missing" in plan["ledger_issues"]
    assert plan["remove"] == []

    docker.containers[0]["health"] = "healthy"
    docker.containers[0]["labels"] = dict(_labels())
    plan = sm.classify_images(sm.inspect_docker(docker, compose, "tg-copy"), state, policy)
    assert plan["delete_allowed"] is False
    assert "current_container_compose_project_mismatch" in plan["ledger_issues"]
    assert "current_container_compose_service_mismatch" in plan["ledger_issues"]
    assert plan["remove"] == []

    docker.containers[0]["labels"] = {
        "com.docker.compose.project": "tg-copy",
        "com.docker.compose.service": "other",
    }
    plan = sm.classify_images(sm.inspect_docker(docker, compose, "tg-copy"), state, policy)
    assert plan["ledger_issues"] == ["current_container_compose_service_mismatch"]
    assert plan["remove"] == []

    docker.containers[0]["labels"] = {
        "com.docker.compose.project": "tg-copy",
        "com.docker.compose.service": "tg-copy",
    }
    plan = sm.classify_images(sm.inspect_docker(docker, compose, "tg-copy"), state, policy)
    assert plan["delete_allowed"] is True
    assert plan["remove"] == [IMG_OLD1]


def test_b2_compose_refs_must_resolve_uniquely_to_current(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path,
        extra_images={IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z")},
    )
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    state = _state_doc()
    policy = _policy(images_keep=2, backup_min_restore_sets=2)

    docker.compose_images = ["tg-copy:cur", "tg-copy:unknown"]
    plan = sm.classify_images(sm.inspect_docker(docker, compose, "tg-copy"), state, policy)
    assert "compose_image_unresolved" in plan["ledger_issues"]
    assert plan["delete_allowed"] is False
    assert plan["remove"] == []

    docker.compose_images = [IMG_CUR, IMG_OLD1]
    plan = sm.classify_images(sm.inspect_docker(docker, compose, "tg-copy"), state, policy)
    assert "compose_current_mismatch" in plan["ledger_issues"]
    assert plan["delete_allowed"] is False
    assert plan["remove"] == []

    docker.compose_images = ["tg-copy:cur"]
    docker.images[IMG_OLD1]["tags"].append("tg-copy:cur")
    plan = sm.classify_images(sm.inspect_docker(docker, compose, "tg-copy"), state, policy)
    assert "compose_image_ambiguous" in plan["ledger_issues"]
    assert plan["delete_allowed"] is False
    assert plan["remove"] == []


def test_b3_safe_unlink_refuses_changed_content(tmp_path):
    stage = tmp_path / "stage"
    stage.mkdir()
    target = stage / "tgcopy-temp.db"
    target.write_bytes(b"original-bytes")
    stat = target.stat()
    expected = {
        "inode": stat.st_ino,
        "dev": stat.st_dev,
        "bytes": stat.st_size,
        "uid": stat.st_uid,
        "mtime_ns": stat.st_mtime_ns,
        "sha256": "0" * 64,
    }
    with pytest.raises(sm.StorageError, match="content changed before delete"):
        sm._safe_unlink_dir(stage, "tgcopy-temp.db", expected)
    assert target.exists()


def test_b3_staging_item_missing_on_fresh_gate_stops_cleanup(tmp_path, monkeypatch):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    _write_backup(backup_dir, db, "tgcopy-cur-000000.db", created=_fresh_stamp(), complete=True)
    staging = runtime / "staging"
    staging.mkdir()
    old = datetime.now(timezone.utc) - timedelta(hours=25)
    target = staging / "old.bin"
    target.write_bytes(b"data")
    os.utime(target, (old.timestamp(), old.timestamp()))

    real_scan = sm._scan_staging
    calls = {"n": 0}

    def fake_scan(backup_dir_arg, runtime_dirs, policy, now, **kwargs):
        calls["n"] += 1
        result = real_scan(backup_dir_arg, runtime_dirs, policy, now, **kwargs)
        # Simulate a concurrent removal after the batch snapshot: the per-item
        # fresh gate must notice the file is no longer removable.
        if calls["n"] >= 6:
            result = dict(result)
            result["files"] = []
        return result

    monkeypatch.setattr(sm, "_scan_staging", fake_scan)
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True)
    assert result["summary"]["removed_temp_files"] == 0
    assert any("temp_no_longer_allowed" in err for err in result["summary"]["errors"])
    assert calls["n"] >= 6
    assert target.exists()


# ---------------------------------------------------------------------------
# B4: bounded multi-generation retention state machine
# ---------------------------------------------------------------------------

def _img(i: int) -> str:
    return "sha256:" + f"{i:x}" * 64


def _ver(i: int) -> str:
    return f"0.1.{50 + i}"


def _rev(i: int) -> str:
    return f"rev{i:04d}"


class _RetentionSim:
    """Multi-generation simulator driving the real maintenance entry point."""

    def __init__(self, tmp_path: Path, cur: int = 2, rb: int = 1):
        from test_ops_storage_maintenance import _base

        self.db, self.data_dir, self.backup_dir, self.runtime, self.compose = _base(tmp_path)
        self.clock = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
        self.tick_n = 0
        self.docker = FakeDocker(
            images={_img(rb): self._image(rb), _img(cur): self._image(cur)},
            containers=[{"id": "c1", "image_id": _img(cur), "image_ref": f"tg-copy:candidate-{cur}"}],
            current="c1",
            compose_images=[_img(cur)],
        )
        self.policy = _policy(
            images_keep=2, backup_keep=3, backup_min_restore_sets=2, backup_soft_bytes=1 << 30
        )
        self._write_state(cur, rb)
        self.compose.write_text(f'services:\n  tg-copy:\n    image: "{_img(cur)}"\n')

    @staticmethod
    def _image(i: int):
        return _image(
            [f"tg-copy:candidate-{i}"],
            labels=_labels(version=_ver(i), revision=_rev(i)),
            created="2026-12-01T00:00:00Z",
        )

    def _tick(self):
        self.tick_n += 1
        conn = sqlite3.connect(self.db)
        conn.execute("insert into library_files(id) values (?)", (1000 + self.tick_n,))
        conn.commit()
        conn.close()

    def _write_state(self, cur: int, rb: int):
        doc = {
            "schema": sm.STATE_SCHEMA,
            "current": {
                "image_id": _img(cur), "image_ref": f"tg-copy:candidate-{cur}",
                "version": _ver(cur), "revision": _rev(cur), "title": "tg-copy",
            },
            "rollback": {
                "image_id": _img(rb), "image_ref": f"tg-copy:candidate-{rb}",
                "version": _ver(rb), "revision": _rev(rb), "title": "tg-copy",
            },
        }
        sm._write_state(self.compose.parent / "state" / "storage-state.json", doc)

    def backup(self, name, *, src, tgt, status="verified", source="maintenance",
               pinned=False, manual=False, at=None):
        at = at or self.clock
        path, _m = _write_backup(
            self.backup_dir, self.db, name, created=at.strftime("%Y-%m-%dT%H:%M:%SZ"),
            status=status, image_id=_img(src), pinned=pinned, manual=manual,
            complete=True, source=source, revision="0019",
        )
        mpath = sm._manifest_path(path)
        m = json.loads(mpath.read_text())
        m["source_deployment"] = {
            "image_id": _img(src), "image_ref": f"tg-copy:candidate-{src}",
            "version": _ver(src), "revision": _rev(src), "title": "tg-copy",
        }
        m["target_rollback"] = {
            "image_id": _img(tgt), "image_ref": f"tg-copy:candidate-{tgt}",
            "version": _ver(tgt), "revision": _rev(tgt), "title": "tg-copy",
        }
        m["source_image_id"] = _img(src)
        m["source_image_ref"] = f"tg-copy:candidate-{src}"
        m["source_version"] = _ver(src)
        m["rollback_image_id"] = _img(tgt)
        m["rollback_image_ref"] = f"tg-copy:candidate-{tgt}"
        m["rollback_compose_ref"] = f"tg-copy:candidate-{tgt}"
        m["deployment_status"] = status
        m["restore_set_id"] = sm._restore_set_id(m["sha256"], _img(src))
        m["image_availability"] = {"mode": "local_immutable_id", "image_id": _img(src)}
        if "compose_binding" in m:
            m["compose_binding"]["image_id"] = _img(src)
        mpath.write_text(json.dumps(m))
        return path

    def maintenance(self, mode="daily", apply=True):
        self.clock += timedelta(minutes=5)
        self._tick()
        return sm.run_maintenance(
            compose=self.compose, db=self.db, backup_dir=self.backup_dir,
            data_dir=self.data_dir, mode=mode, apply=apply, service="tg-copy",
            policy=self.policy, docker=self.docker,
            state_dir=self.compose.parent / "state", now=self.clock,
        )

    def deploy(self, i: int, prev: int, *, fail=False):
        self.clock += timedelta(minutes=10)
        self._tick()
        self.docker.images[_img(i)] = self._image(i)
        if fail:
            self.backup(f"tgcopy-pre-deploy-{i:02d}.db", src=prev, tgt=prev, status="failed", source="deploy")
            return None
        self.backup(f"tgcopy-pre-deploy-{i:02d}.db", src=prev, tgt=prev, status="deployed", source="deploy")
        self.docker.containers[0]["image_id"] = _img(i)
        self.docker.containers[0]["image_ref"] = f"tg-copy:candidate-{i}"
        self.docker.compose_images = [_img(i)]
        self.compose.write_text(f'services:\n  tg-copy:\n    image: "{_img(i)}"\n')
        self._write_state(i, prev)
        return self.maintenance(mode="post-deploy")

    def set_names(self) -> set[str]:
        return {p.name for p in self.backup_dir.glob("*.db")}

    def image_rm_calls(self) -> list[list[str]]:
        return [c for c in self.docker.calls if c[:2] == ["image", "rm"]]


def test_b4_multi_generation_retention_is_bounded(tmp_path, monkeypatch):
    sim = _RetentionSim(tmp_path)
    sim.clock = datetime(2026, 11, 30, 23, 0, tzinfo=timezone.utc)
    sim.backup("tgcopy-initial.db", src=2, tgt=1, at=sim.clock)
    sim.clock = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(sm, "_now", lambda: sim.clock)

    r = sim.maintenance("daily")
    assert r["outcome"] == "completed", r["summary"]
    assert sim.image_rm_calls() == []
    assert len(sim.set_names()) == 2

    for i, prev in ((3, 2), (4, 3)):
        r = sim.deploy(i, prev)
        assert r["outcome"] == "completed", (i, r["summary"])
        assert sim.image_rm_calls()[-1] == ["image", "rm", _img(prev - 1)]
        assert {k for k in sim.docker.images} == {_img(prev), _img(i)}
        assert len(sim.set_names()) <= 4
        assert r["status"]["managed"]["backups"]["qualified_restore_sets"] >= 2
        assert r["status"]["managed"]["backups"]["blocked_by_restore_set"] == []

    # Daily timer: refresh once at the 20h window, then no_op until the next one.
    sim.clock += timedelta(hours=20)
    r = sim.maintenance("daily")
    assert r["outcome"] == "completed" and r["summary"]["created_backup_sets"] == 1
    assert r["summary"]["removed_backup_sets"] == 0
    sim.clock += timedelta(hours=4)
    r = sim.maintenance("daily")
    assert r["outcome"] == "no_op", r["summary"]
    assert set(sim.docker.images) == {_img(3), _img(4)}
    # Two further daily refreshes rotate the third slot but never grow unbounded.
    for _ in range(2):
        sim.clock += timedelta(hours=24)
        r = sim.maintenance("daily")
        assert r["outcome"] in ("completed", "no_op"), r["summary"]
        assert r["summary"].get("errors") == []
        assert len(sim.set_names()) <= 4
        assert set(sim.docker.images) == {_img(3), _img(4)}

    # Failed deployment: its failed pre-deploy backup is history and must not be
    # counted as retention material; the pulled image is cleaned.
    sim.deploy(5, 4, fail=True)
    sim.clock += timedelta(hours=1)
    r = sim.maintenance("daily")
    assert r["summary"].get("errors") == []
    assert _img(5) not in sim.docker.images
    assert "tgcopy-pre-deploy-05.db" in sim.set_names()
    assert r["status"]["managed"]["backups"]["qualified_restore_sets"] >= 2

    r = sim.deploy(6, 4)
    assert r["outcome"] == "completed", r["summary"]
    assert set(sim.docker.images) == {_img(4), _img(6)}
    r = sim.deploy(7, 6)
    assert r["outcome"] == "completed", r["summary"]
    assert set(sim.docker.images) == {_img(6), _img(7)}
    assert len(sim.set_names()) <= 4
    for call in sim.image_rm_calls():
        assert call == ["image", "rm", call[2]] and call[2].startswith("sha256:")


def test_b4_special_protection_over_target_has_explicit_reason_and_exit(tmp_path, monkeypatch):
    sim = _RetentionSim(tmp_path)
    sim.clock = datetime(2026, 11, 30, 23, 0, tzinfo=timezone.utc)
    sim.backup("tgcopy-initial.db", src=2, tgt=1, at=sim.clock)
    sim.clock = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(sm, "_now", lambda: sim.clock)

    sim.maintenance("daily")
    sim.deploy(3, 2)
    sim.deploy(4, 3)
    sim.clock += timedelta(hours=20)
    sim.maintenance("daily")
    sim.clock += timedelta(hours=4)
    sim.maintenance("daily")
    sim.clock += timedelta(hours=24)
    sim.maintenance("daily")

    # Operator-added special protection: an older pinned restore set and a manual
    # copy; neither can be removed by automatic rotation.
    sim.docker.images[_img(2)] = sim._image(2)
    pinned = sim.backup("tgcopy-pinned-old.db", src=2, tgt=2, pinned=True, at=sim.clock - timedelta(hours=30))
    manual = sim.backup("tgcopy-manual.db", src=4, tgt=3, manual=True, at=sim.clock)
    legacy = sim.backup_dir / "tgcopy-legacy-20261101.db"
    legacy.write_bytes(b"legacy-not-managed")

    plan = sim.maintenance("daily", apply=False)
    backups = plan["status"]["managed"]["backups"]
    blocked = {item["name"]: item for item in backups["blocked_by_restore_set"]}
    assert pinned.name in blocked
    assert _img(2) in blocked[pinned.name]["images"]
    assert "pinned" in blocked[pinned.name]["reasons"]
    graph = {g["name"]: g for g in backups["retention_graph"]}
    assert "manual_or_unique_copy" in graph[manual.name]["reasons"]
    assert graph[manual.name]["retained"] is True
    assert "images_over_target" in plan["status"]["reasons"]
    assert plan["status"]["managed"]["images"]["count"] == 3
    assert plan["status"]["managed"]["backups"]["retention_exit_condition"]
    assert plan["plan"]["remove_images"] == []
    assert "restore_sets_below_minimum" not in plan["plan"]["deletion_blocked"]

    applied = sim.maintenance("daily")
    assert applied["summary"]["removed_images"] == 0
    assert pinned.exists() and manual.exists() and legacy.exists()
    assert {_img(2), _img(3), _img(4)} <= set(sim.docker.images)
    assert applied["status"]["managed"]["backups"]["blocked_by_restore_set"]

    # Release path: the operator explicitly clears the pin/manual flags; only then
    # may the old set and its image leave through the normal gate.
    for path in (pinned, manual):
        mpath = sm._manifest_path(path)
        m = json.loads(mpath.read_text())
        m["pinned"] = False
        m["manual"] = False
        mpath.write_text(json.dumps(m))
    released = sim.maintenance("daily")
    assert released["summary"].get("errors") == []
    assert not pinned.exists()
    assert manual.exists()  # newest set stays as latest_recoverable
    assert _img(2) not in sim.docker.images
    assert legacy.exists()


def test_b4_failed_restore_set_creation_never_deletes(tmp_path, monkeypatch):
    sim = _RetentionSim(tmp_path)
    sim.clock = datetime(2026, 11, 30, 23, 0, tzinfo=timezone.utc)
    sim.backup("tgcopy-initial.db", src=2, tgt=1, at=sim.clock)
    sim.clock = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(sm, "_now", lambda: sim.clock)

    sim.maintenance("daily")
    sim.deploy(3, 2)
    sim.deploy(4, 3)
    sim.docker.images[_img(9)] = sim._image(9)
    for i, hours in enumerate((70, 60, 50)):
        sim.backup(f"tgcopy-old-{i}.db", src=3, tgt=3, at=sim.clock - timedelta(hours=hours))
    sim.clock += timedelta(hours=21)

    before_sets = sim.set_names()
    before_images = set(sim.docker.images)
    rm_calls_before = len(sim.image_rm_calls())
    real_backup = sm.backup_sqlite.backup

    def broken_backup(db, destination):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(sm.backup_sqlite, "backup", broken_backup)
    failed = sim.maintenance("daily")
    assert failed["outcome"] == "blocked"
    assert failed["summary"]["backup_create_failed"] is True
    assert failed["summary"]["removed_backup_sets"] == 0
    assert failed["summary"]["removed_images"] == 0
    assert len(sim.image_rm_calls()) == rm_calls_before
    assert sim.set_names() == before_sets
    assert set(sim.docker.images) == before_images
    assert any("backup_create_failed" in e for e in failed["summary"]["errors"])
    assert "backup_create_failed" in failed["status"]["reasons"]
    assert failed["summary"].get("skipped_categories")

    monkeypatch.setattr(sm.backup_sqlite, "backup", real_backup)
    fixed = sim.maintenance("daily")
    assert fixed["summary"].get("errors") == []
    assert fixed["outcome"] == "completed"
    assert _img(9) not in sim.docker.images
    assert fixed["summary"]["created_backup_sets"] == 1
    assert fixed["summary"]["removed_backup_sets"] >= 1
    assert set(sim.docker.images) == {_img(3), _img(4)}
    assert len(sim.set_names()) <= 4


def test_b4_foreign_container_and_unknown_image_are_protected(tmp_path, monkeypatch):
    sim = _RetentionSim(tmp_path)
    sim.clock = datetime(2026, 11, 30, 23, 0, tzinfo=timezone.utc)
    sim.backup("tgcopy-initial.db", src=2, tgt=1, at=sim.clock)
    sim.clock = datetime(2026, 12, 1, 0, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(sm, "_now", lambda: sim.clock)
    sim.maintenance("daily")

    # Unreferenced tg-copy image with valid identity is removed normally.
    sim.docker.images[_img(9)] = sim._image(9)
    r = sim.maintenance("daily")
    assert _img(9) not in sim.docker.images
    assert sim.image_rm_calls()[-1] == ["image", "rm", _img(9)]

    # A foreign container referencing an image protects it (no deletion).
    sim.docker.images[_img(8)] = sim._image(8)
    sim.docker.containers.append(
        {"id": "c-foreign", "image_id": _img(8), "image_ref": "foreign:latest", "labels": {}}
    )
    r = sim.maintenance("daily")
    assert _img(8) in sim.docker.images
    assert r["summary"]["removed_images"] == 0
    assert "images_over_target" in r["status"]["reasons"]

    sim.docker.containers = [c for c in sim.docker.containers if c["id"] != "c-foreign"]
    # A tg-copy-tagged image with missing OCI identity is protected as unknown.
    unknown = _image(["tg-copy:candidate-7"], labels={}, created="2026-12-01T00:00:00Z")
    sim.docker.images[_img(7)] = unknown
    r = sim.maintenance("daily")
    assert _img(8) not in sim.docker.images  # now removable
    assert _img(7) in sim.docker.images  # unknown identity stays
    assert "images_over_target" in r["status"]["reasons"]

    # Removing the unknown image by hand releases the over-target state.
    sim.docker.images.pop(_img(7))
    r = sim.maintenance("daily")
    assert r["summary"].get("errors") == []
    assert set(sim.docker.images) == {_img(1), _img(2)}
    assert "images_over_target" not in r["status"]["reasons"]


# --------------------------------------------------------------------------
# C: rotated container logs and script backups are really accounted for
# --------------------------------------------------------------------------


def test_c_rotated_container_logs_are_measured(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    log = tmp_path / "c1-json.log"
    log.write_bytes(b"L" * 1000)
    (tmp_path / "c1-json.log.1").write_bytes(b"R" * 400)
    (tmp_path / "c1-json.log.2").write_bytes(b"R" * 200)
    # Same prefix but not a rotation suffix: never counted, never guessed.
    (tmp_path / "c1-json.log.old").write_bytes(b"X" * 999)
    docker.log_path = str(log)
    policy = _policy(
        images_keep=2,
        backup_keep=3,
        backup_min_restore_sets=0,
    )
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=policy)
    assert result["ok"] is True
    status = json.loads((compose.parent / "state" / "storage-status.json").read_text())
    logs = status["managed"]["logs"]
    assert logs["container_bytes"] == 1600
    assert logs["container_rotated_files"] == 2
    assert logs["container_rotated_bytes"] == 600
    assert logs["container_files"] == 3
    assert logs["container_complete"] is True
    assert logs["total_bytes"] == 1600 + logs["app_bytes"]
    comp = status["managed"]["components"]
    assert comp["container_log_bytes"] == 1600
    assert comp["container_log_rotated_bytes"] == 600
    assert status["managed"]["known_total_bytes"] == (
        comp["files_bytes"] + comp["image_estimate_bytes"] + 1600
    )
    assert "container_log_rotated_unknown" not in status["reasons"]


def test_c_rotated_container_log_symlink_is_reported_incomplete(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    log = tmp_path / "c1-json.log"
    log.write_bytes(b"L" * 100)
    target = tmp_path / "outside.txt"
    target.write_bytes(b"O" * 777)
    os.symlink(target, tmp_path / "c1-json.log.1")
    docker.log_path = str(log)
    result = _run(
        docker,
        db,
        data_dir,
        backup_dir,
        compose,
        apply=True,
        policy=_policy(images_keep=2, backup_keep=3, backup_min_restore_sets=0),
    )
    assert result["ok"] is True
    status = json.loads((compose.parent / "state" / "storage-status.json").read_text())
    logs = status["managed"]["logs"]
    assert logs["container_bytes"] == 100
    assert logs["container_complete"] is False
    assert status["complete"] is False
    assert "container_log_rotated_unknown" in status["partial_reasons"]
    assert "incomplete_inventory" in status["reasons"]
    # The symlink target is never followed into the budget.
    assert status["managed"]["components"]["container_log_bytes"] == 100


def test_c_ledger_counts_script_backups_and_hardlink_dedupe(tmp_path):
    import storage_ledger

    state = tmp_path / "state"
    state.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    backups = tmp_path / "backups"
    backups.mkdir()
    compose = tmp_path / "tg-copy"
    (compose / "scripts" / ".backup-iter071-20261225T000000Z").mkdir(parents=True)
    script_backup = compose / "scripts" / ".backup-iter071-20261225T000000Z"
    (script_backup / "deploy_app.py").write_bytes(b"p" * 300)
    (script_backup / "storage_maintenance.py").write_bytes(b"m" * 200)
    # Unrelated directory under scripts/ (not a backup) is not this item.
    (compose / "scripts" / "runtime-cache").mkdir()
    (compose / "scripts" / "runtime-cache" / "x.bin").write_bytes(b"z" * 50)
    # Hardlink between the script backup and a data-dir file: counted once
    # across the whole ledger pass.
    (data / "cache").mkdir()
    os.link(script_backup / "deploy_app.py", data / "cache" / "dup.py")

    ledger = storage_ledger.collect_ledger(
        state_dir=state,
        data_dir=data,
        backup_dir=backups,
        compose_dir=compose,
        now=datetime.now(timezone.utc),
        budget_bytes=10_000,
    )
    legacy_items = {i["id"]: i for i in ledger["groups"]["protected_legacy"]["items"]}
    item = legacy_items["legacy.script_backups"]
    assert item["files"] == 2
    assert item["complete"] is True
    # deploy_app.py was already counted under data/cache (cache scans first),
    # so the script backup adds only its unshared 200 bytes.
    assert item["logical_bytes"] == 200
    assert ledger["protected_legacy_bytes"] == 200
    assert ledger["known_total_bytes"] == 500  # cache 300 + script backup 200
    assert ledger["complete"] is True
