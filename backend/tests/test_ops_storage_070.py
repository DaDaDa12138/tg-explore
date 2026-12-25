"""Iteration 070 B1: strict image ledger, material trust separation, shared deletion gate."""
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
from test_ops_storage_maintenance import (  # noqa: F401
    IMG_CUR,
    IMG_OLD1,
    IMG_OLD2,
    IMG_OLD3,
    IMG_RB,
    SECRET,
    FakeDocker,
    _base,
    _fresh_stamp,
    _image,
    _labels,
    _material_env,
    _policy,
    _run,
    _state_doc,
    _token,
    _write_backup,
    _write_material_state,
)


def _rm_calls(docker):
    return [call for call in docker.calls if call[:2] == ["image", "rm"]]


def _record_unlinks(monkeypatch):
    calls = []
    original = sm._safe_unlink_dir

    def recording(directory, name, expected=None):
        calls.append((str(directory), name))
        return original(directory, name, expected)

    monkeypatch.setattr(sm, "_safe_unlink_dir", recording)
    return calls


# --------------------------------------------------------------------------
# S1: current + rollback (LKG) strict image ledger
# --------------------------------------------------------------------------


def test_s1_wrong_rollback_oci_version_blocks_removal(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path, extra_images={IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z")}
    )
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    docker.images[IMG_RB]["labels"] = _labels(version="9.9.9", revision="abc123")
    inv = sm.inspect_docker(docker, compose, "tg-copy")
    plan = sm.classify_images(inv, _state_doc(), _policy(images_keep=2))
    assert plan["remove"] == []
    assert "ledger_rollback_version_mismatch" in plan["ledger_issues"]
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=_policy(images_keep=2))
    assert result["summary"]["removed_images"] == 0
    assert _rm_calls(docker) == []
    assert IMG_OLD1 in docker.images


def test_s1_wrong_rollback_oci_revision_blocks_removal(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path, extra_images={IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z")}
    )
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    docker.images[IMG_RB]["labels"] = _labels(version="0.1.52", revision="deadbeef")
    inv = sm.inspect_docker(docker, compose, "tg-copy")
    plan = sm.classify_images(inv, _state_doc(), _policy(images_keep=2))
    assert plan["remove"] == []
    assert "ledger_rollback_revision_mismatch" in plan["ledger_issues"]
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=_policy(images_keep=2))
    assert result["summary"]["removed_images"] == 0
    assert _rm_calls(docker) == []


def test_s1_current_equals_rollback_blocks_removal(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path, extra_images={IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z")}
    )
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    _write_material_state(compose, rollback=IMG_CUR)
    inv = sm.inspect_docker(docker, compose, "tg-copy")
    plan = sm.classify_images(inv, _state_doc(rollback=IMG_CUR), _policy(images_keep=2))
    assert plan["remove"] == []
    assert "current_equals_rollback" in plan["ledger_issues"]
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=_policy(images_keep=2))
    assert result["summary"]["removed_images"] == 0
    assert _rm_calls(docker) == []
    assert IMG_OLD1 in docker.images


def test_s1_normal_case_deletes_exactly_unreferenced_old_images(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path,
        extra_images={
            IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z"),
            IMG_OLD2: _image(["tg-copy:old2"], created="2026-12-11T00:00:00Z"),
        },
    )
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    policy = _policy(images_keep=2)
    plan = _run(docker, db, data_dir, backup_dir, compose, apply=False, policy=policy)["plan"]
    assert {entry["id"] for entry in plan["remove_images"]} == {IMG_OLD1, IMG_OLD2}
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=policy)
    assert result["summary"]["removed_images"] == 2
    assert {call[2] for call in _rm_calls(docker)} == {IMG_OLD1, IMG_OLD2}
    assert IMG_CUR in docker.images and IMG_RB in docker.images


def test_s1_missing_ledger_fields_stopped_container_and_compose_mismatch_fail_closed(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path, extra_images={IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z")}
    )
    state = _state_doc()
    del state["current"]["version"]
    del state["rollback"]["revision"]
    inv = sm.inspect_docker(docker, compose, "tg-copy")
    plan = sm.classify_images(inv, state, _policy(images_keep=2))
    assert plan["remove"] == []
    assert "ledger_current_version_missing" in plan["ledger_issues"]
    assert "ledger_rollback_revision_missing" in plan["ledger_issues"]

    docker.containers[0]["state"] = "exited"
    inv = sm.inspect_docker(docker, compose, "tg-copy")
    plan = sm.classify_images(inv, _state_doc(), _policy(images_keep=2))
    assert plan["remove"] == []
    assert "current_container_not_running" in plan["ledger_issues"]

    docker.containers[0]["state"] = "running"
    docker.containers[0]["health"] = "unhealthy"
    inv = sm.inspect_docker(docker, compose, "tg-copy")
    plan = sm.classify_images(inv, _state_doc(), _policy(images_keep=2))
    assert plan["remove"] == []
    assert "current_container_unhealthy" in plan["ledger_issues"]

    docker.containers[0]["health"] = "healthy"
    docker.compose_images = ["tg-copy:other"]
    inv = sm.inspect_docker(docker, compose, "tg-copy")
    plan = sm.classify_images(inv, _state_doc(), _policy(images_keep=2))
    assert plan["remove"] == []
    assert "compose_current_mismatch" in plan["ledger_issues"]


def test_s1_unavailable_inventory_and_foreign_refs_fail_closed(tmp_path):
    inv = sm.DockerInventory(available=False, error="daemon down")
    plan = sm.classify_images(inv, _state_doc(), _policy(images_keep=2))
    assert plan["delete_allowed"] is False
    assert plan["remove"] == []
    assert "docker_unavailable" in plan["ledger_issues"]

    foreign = "sha256:" + "4" * 64
    images = {
        IMG_CUR: _image(["tg-copy:cur"], created="2026-12-24T00:00:00Z"),
        IMG_RB: _image(["tg-copy:rb"], created="2026-12-23T00:00:00Z"),
        IMG_OLD1: _image(["tg-copy:old1", "other:1"], created="2026-12-10T00:00:00Z"),
        foreign: _image(["tg-copy:foreign", "other:foreign"], created="2026-12-09T00:00:00Z"),
    }
    docker = FakeDocker(
        images=images,
        containers=[{"id": "c1", "image_id": IMG_CUR, "image_ref": "tg-copy:cur"}],
        current="c1",
        compose_images=["tg-copy:cur"],
    )
    compose = tmp_path / "compose.yml"
    compose.write_text("services:\n  tg-copy:\n    image: tg-copy:cur\n")
    inv = sm.inspect_docker(docker, compose, "tg-copy")
    plan = sm.classify_images(inv, _state_doc(), _policy(images_keep=2))
    assert plan["remove"] == []
    assert "foreign_tag" in plan["protected"][IMG_OLD1]
    assert "foreign_tag" in plan["protected"][foreign]


# --------------------------------------------------------------------------
# S2: trust-domain separation and material / drill grading
# --------------------------------------------------------------------------


def test_s2_app_writable_manifest_copy_does_not_lower_restore_barrier(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    host_dir = tmp_path / "host-backups"
    host_dir.mkdir()
    destination, manifest = _write_backup(
        host_dir, db, "tgcopy-host.db", created=_fresh_stamp(), complete=True
    )
    app_dir = data_dir / "backups"
    app_dir.mkdir(mode=0o750, exist_ok=True)
    for name in (
        destination.name,
        destination.name + sm.MANIFEST_SUFFIX,
        manifest["secret_copy_file"],
        manifest["compose_copy_file"],
    ):
        shutil.copy2(host_dir / name, app_dir / name)
    policy = _policy(images_keep=2, backup_min_restore_sets=2)
    external = sm.scan_backups(app_dir, policy, docker=docker, service="tg-copy", trusted=False)
    assert external["scan_complete"] is True
    assert len(external["verified"]) == 1
    item = external["verified"][0]
    assert item["trusted"] is False
    assert item["trust_domain"] == "app"
    assert item["material_status"] == "db_verified"
    assert item["restore_complete"] is False
    plan = _run(docker, db, data_dir, host_dir, compose, apply=False, policy=policy)["plan"]
    assert plan["restore_sets"] == 1
    assert plan["create_restore_sets"] >= 1
    assert "restore_sets_below_minimum" in plan["deletion_blocked"]
    result = _run(docker, db, data_dir, host_dir, compose, apply=True, policy=policy)
    assert result["summary"]["created_backup_sets"] >= 1


def test_s2_verify_materials_requires_same_full_image_id_no_binding_fallback(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    destination, manifest = _write_backup(
        backup_dir, db, "tgcopy-set.db", created=_fresh_stamp(), complete=True
    )
    ok = sm._verify_materials(destination, manifest, docker=docker, service="tg-copy")
    assert ok["status"] == "material_verified"

    # The old fallback accepted binding.image_id as compose proof even when it
    # differed from source_deployment.image_id. That path must now fail.
    bypass = json.loads(json.dumps(manifest))
    bypass["compose_binding"]["image_id"] = IMG_RB
    compose_copy = destination.with_name(bypass["compose_copy_file"])
    compose_copy.write_text(f'services:\n  tg-copy:\n    image: "{IMG_RB}"\n')
    sha = sm._sha256(compose_copy)
    bypass["compose_binding"]["compose_sha256"] = sha
    bypass["compose_copy_sha256"] = sha
    failed = sm._verify_materials(destination, bypass, docker=docker, service="tg-copy")
    assert failed["status"] == "failed"
    assert "compose_binding_image_mismatch" in failed["evidence"]["reasons"]

    # A tag/reference in compose is not a pinned full image ID.
    tag_manifest = json.loads(json.dumps(manifest))
    compose_copy.write_text('services:\n  tg-copy:\n    image: "tg-copy:cur"\n')
    sha = sm._sha256(compose_copy)
    tag_manifest["compose_binding"]["compose_sha256"] = sha
    tag_manifest["compose_copy_sha256"] = sha
    unpinned = sm._verify_materials(destination, tag_manifest, docker=docker, service="tg-copy")
    assert unpinned["status"] == "db_verified"
    assert "compose_not_pinned" in unpinned["evidence"]["reasons"]


def test_s2_declared_target_rollback_must_match_real_oci_version(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    destination, manifest = _write_backup(
        backup_dir, db, "tgcopy-set.db", created=_fresh_stamp(), complete=True
    )
    wrong_version = json.loads(json.dumps(manifest))
    wrong_version["target_rollback"]["version"] = "9.9.9"
    result = sm._verify_materials(destination, wrong_version, docker=docker, service="tg-copy")
    assert result["status"] == "failed"
    assert "target_rollback_identity_mismatch" in result["evidence"]["reasons"]

    missing_version = json.loads(json.dumps(manifest))
    missing_version["target_rollback"]["version"] = ""
    result = sm._verify_materials(destination, missing_version, docker=docker, service="tg-copy")
    assert result["status"] == "failed"
    assert "target_rollback_incomplete" in result["evidence"]["reasons"]


def test_s2_secret_pairing_requires_every_account_token_and_never_returns_raw(tmp_path):
    db, data_dir, backup_dir, runtime, compose = _base(tmp_path)
    assert sm._verify_secret_pairing(db, SECRET) == ("ok", "fernet_hmac_match")
    wrong_token = _token("f" * 96)
    conn = sqlite3.connect(db)
    conn.execute("insert into accounts(session_enc) values (?)", (wrong_token,))
    conn.commit()
    conn.close()
    result = sm._verify_secret_pairing(db, SECRET)
    assert result == ("mismatch", "fernet_hmac_mismatch")
    assert SECRET not in repr(result) and wrong_token not in repr(result)
    conn = sqlite3.connect(db)
    conn.execute("insert into accounts(session_enc) values (?)", ("not-a-fernet-token",))
    conn.commit()
    conn.close()
    result = sm._verify_secret_pairing(db, SECRET)
    assert result == ("unproven", "unsupported_encrypted_material")
    assert SECRET not in repr(result)


def test_s2_manifest_self_reported_drill_is_not_verified_and_no_secret_leak(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    _write_backup(
        backup_dir, db, "tgcopy-drilled.db", created=_fresh_stamp(), complete=True, drill=True
    )
    scan = sm.scan_backups(backup_dir, _policy(), docker=docker, service="tg-copy")
    item = scan["verified"][0]
    assert item["restore_complete"] is True
    assert item["restore_drill_verified"] is False
    drill = item["material_evidence"]["drill"]
    assert drill["status"] == "claimed_unverified"
    assert drill["verified"] is False
    assert drill["reason"] == "manifest_self_report_only"
    serialized = json.dumps(scan, default=str)
    assert SECRET not in serialized
    assert _token(SECRET) not in serialized


def test_s2_db_only_material_is_not_restore_complete_and_drill_graded(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    _write_backup(backup_dir, db, "tgcopy-dbonly.db", created="2026-12-20T00:00:00Z", complete=False)
    _write_backup(
        backup_dir, db, "tgcopy-drilled.db", created=_fresh_stamp(), complete=True, drill=True
    )
    scan = sm.scan_backups(backup_dir, _policy(), docker=docker, service="tg-copy")
    by_name = {item["name"]: item for item in scan["verified"]}
    dbonly = by_name["tgcopy-dbonly.db"]
    assert dbonly["material_status"] == "db_verified"
    assert dbonly["restore_complete"] is False
    assert dbonly["restore_drill_verified"] is False
    drilled = by_name["tgcopy-drilled.db"]
    assert drilled["material_status"] == "material_verified"
    assert drilled["restore_complete"] is True
    assert drilled["restore_drill_verified"] is False


# --------------------------------------------------------------------------
# S3: shared authoritative gate, rescanning, and fail-closed execution
# --------------------------------------------------------------------------


def test_s3_unhealthy_current_blocks_plan_and_execute(tmp_path, monkeypatch):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path, extra_images={IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z")}
    )
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    docker.containers[0]["health"] = "unhealthy"
    unlinks = _record_unlinks(monkeypatch)
    policy = _policy(images_keep=2)
    plan = _run(docker, db, data_dir, backup_dir, compose, apply=False, policy=policy)["plan"]
    assert plan["remove_images"] == []
    assert "image_ledger_issues" in plan["deletion_blocked"]
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=policy)
    assert result["summary"]["removed_images"] == 0
    assert result["summary"]["removed_backup_sets"] == 0
    assert result["summary"]["removed_temp_files"] == 0
    assert _rm_calls(docker) == []
    assert unlinks == []
    assert "image_removal" in result["summary"]["skipped_categories"]
    assert result["summary"].get("closed_reason")


def test_s3_missing_lkg_closes_backup_image_and_staging_categories(tmp_path, monkeypatch):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path, extra_images={IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z")}
    )
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    staging = runtime / "staging"
    staging.mkdir(parents=True)
    temp = staging / "old.tmp"
    temp.write_text("stale")
    os.utime(temp, (1, 1))
    del docker.images[IMG_RB]
    unlinks = _record_unlinks(monkeypatch)
    policy = _policy(images_keep=2)
    plan = _run(docker, db, data_dir, backup_dir, compose, apply=False, policy=policy)["plan"]
    assert plan["remove_images"] == []
    assert "image_ledger_issues" in plan["deletion_blocked"]
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=policy)
    assert result["summary"]["removed_images"] == 0
    assert result["summary"]["removed_backup_sets"] == 0
    assert result["summary"]["removed_temp_files"] == 0
    assert _rm_calls(docker) == []
    assert unlinks == []
    assert temp.exists()
    assert set(result["summary"]["skipped_categories"]) >= {
        "backup_removal", "image_removal", "staging_cleanup"
    }
    assert result["summary"].get("closed_reason")


def test_s3_state_lock_probe_failure_closes_all_destructive_categories(tmp_path, monkeypatch):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path, extra_images={IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z")}
    )
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    unlinks = _record_unlinks(monkeypatch)
    monkeypatch.setattr(sm, "_state_lock_held", lambda _state_dir: False)
    policy = _policy(images_keep=2)
    plan = _run(docker, db, data_dir, backup_dir, compose, apply=False, policy=policy)["plan"]
    assert [entry["id"] for entry in plan["remove_images"]] == [IMG_OLD1]
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=policy)
    assert result["summary"]["removed_images"] == 0
    assert result["summary"]["removed_backup_sets"] == 0
    assert result["summary"]["removed_temp_files"] == 0
    assert _rm_calls(docker) == []
    assert unlinks == []
    assert "state_lock_not_held" in result["summary"]["errors"]
    assert "image_removal" in result["summary"]["skipped_categories"]


def test_s3_image_loop_rechecks_gate_after_first_removal(tmp_path, monkeypatch):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path,
        extra_images={
            IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z"),
            IMG_OLD2: _image(["tg-copy:old2"], created="2026-12-11T00:00:00Z"),
        },
    )
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    original = docker.run_result
    removed = []

    def run_result(args, **kwargs):
        result = original(args, **kwargs)
        if args[:2] == ["image", "rm"] and result[0] == 0:
            removed.append(args[2])
            if len(removed) == 1:
                # The LKG disappears after the first deletion: the next round
                # must re-read the ledger and stop before any further rm.
                sm._write_state(
                    compose.parent / "state" / "storage-state.json",
                    _state_doc(rollback=IMG_OLD3),
                )
        return result

    monkeypatch.setattr(docker, "run_result", run_result)
    result = _run(
        docker, db, data_dir, backup_dir, compose, apply=True, policy=_policy(images_keep=2)
    )
    assert len(removed) == 1
    assert result["summary"]["removed_images"] == 1
    assert len(_rm_calls(docker)) == 1
    assert IMG_OLD2 in docker.images
    assert "image:ledger_rollback_missing" in result["summary"]["errors"]
    assert result["summary"].get("closed_reason") == "image_gate_failed"
    assert "staging_cleanup" in result["summary"]["skipped_categories"]


def test_s3_backup_sidecar_must_bind_to_same_set(tmp_path, monkeypatch):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path, extra_images={IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z")}
    )
    a, manifest_a = _write_backup(
        backup_dir, db, "tgcopy-a.db", created="2026-12-20T00:00:00Z", complete=True
    )
    b, manifest_b = _write_backup(
        backup_dir, db, "tgcopy-b.db", created="2026-12-21T00:00:00Z", complete=True
    )
    _write_backup(backup_dir, db, "tgcopy-c.db", created=_fresh_stamp(), complete=True)
    # Same secret content, but the manifest points at another set's copy file.
    # _verify_manifest alone would pass; execution must reject the unbound sidecar.
    manifest_a["secret_copy_file"] = manifest_b["secret_copy_file"]
    sm.write_manifest(a, manifest_a)
    unlinks = _record_unlinks(monkeypatch)
    policy = _policy(images_keep=2, backup_keep=2, backup_min_restore_sets=2)
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=policy)
    assert result["summary"]["removed_backup_sets"] == 0
    assert result["summary"].get("closed_reason") == "backup_sidecar_unsafe"
    assert a.exists() and b.exists()
    assert unlinks == []


def test_s3_post_delete_protection_failure_prevents_unlink(tmp_path, monkeypatch):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    for day, name in ((20, "tgcopy-a.db"), (21, "tgcopy-b.db"), (22, "tgcopy-c.db")):
        _write_backup(
            backup_dir, db, name, created=f"2026-12-{day}T00:00:00Z", complete=True
        )
    original = sm._restore_set_facts

    def guarded(backups, external):
        if len((backups or {}).get("verified") or []) < 3:
            return [], [], set()
        return original(backups, external)

    monkeypatch.setattr(sm, "_restore_set_facts", guarded)
    unlinks = _record_unlinks(monkeypatch)
    policy = _policy(backup_keep=2, backup_min_restore_sets=2)
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=policy)
    assert result["summary"]["removed_backup_sets"] == 1
    assert result["summary"].get("closed_reason") == "post_delete_gate_failed"
    assert any("post_delete_protection_failed" in error for error in result["summary"]["errors"])
    assert len(unlinks) == 4
    assert (backup_dir / "tgcopy-a.db").exists()
    assert not (backup_dir / "tgcopy-b.db").exists()
    assert (backup_dir / "tgcopy-c.db").exists()


def test_s3_scan_verify_hash_is_never_false(tmp_path, monkeypatch):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path, extra_images={IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z")}
    )
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    seen = []
    original = sm.scan_backups

    def spy(*args, **kwargs):
        seen.append(kwargs.get("verify_hash", True))
        return original(*args, **kwargs)

    monkeypatch.setattr(sm, "scan_backups", spy)
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=_policy(images_keep=2))
    assert result["summary"]["removed_images"] == 1
    assert seen and all(seen)


# --------------------------------------------------------------------------
# Retention: 2 images, 3 host sets, >=2 independent material sets
# --------------------------------------------------------------------------


def test_retention_keeps_current_lkg_three_sets_and_unrecoverable_old_set(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path,
        extra_images={
            IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z"),
            IMG_OLD2: _image(["tg-copy:old2"], created="2026-12-11T00:00:00Z"),
        },
    )
    now = datetime.now(timezone.utc)
    # Three independent material-verified host sets plus one older DB-only set.
    for index, hours in enumerate((48, 24, 1), start=1):
        stamp = (now - timedelta(hours=hours)).isoformat()
        _write_backup(
            backup_dir, db, f"tgcopy-material-{index}.db", created=stamp, complete=True
        )
    db_only = _write_backup(
        backup_dir,
        db,
        "tgcopy-dbonly-old.db",
        created=(now - timedelta(hours=72)).isoformat(),
        complete=False,
    )[0]
    policy = _policy(
        images_keep=2, backup_keep=3, backup_min_restore_sets=2
    )
    plan = _run(docker, db, data_dir, backup_dir, compose, apply=False, policy=policy)["plan"]
    assert {entry["id"] for entry in plan["remove_images"]} == {IMG_OLD1, IMG_OLD2}
    assert plan["restore_sets"] == 3
    assert "material_unverified" in plan["backup_protected"]["tgcopy-dbonly-old.db"]
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=policy)
    assert result["summary"]["removed_images"] == 2
    assert result["summary"]["removed_backup_sets"] == 0
    assert IMG_CUR in docker.images and IMG_RB in docker.images
    assert db_only.exists()
    assert len(list(backup_dir.glob("tgcopy-material-*.db"))) == 3


def test_s3_future_restore_timestamp_closes_destructive_categories(tmp_path, monkeypatch):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path,
        extra_images={IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z")},
    )
    future = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    _write_backup(backup_dir, db, "tgcopy-future.db", created=future, complete=True)
    unlinks = _record_unlinks(monkeypatch)
    policy = _policy(images_keep=2)
    plan = _run(docker, db, data_dir, backup_dir, compose, apply=False, policy=policy)["plan"]
    assert "restore_timestamp_future" in plan["deletion_blocked"]
    assert plan["remove_images"] == []
    assert plan["remove_backup_sets"] == []
    assert plan["remove_temp_files"] == []
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=policy)
    assert _rm_calls(docker) == []
    assert unlinks == []
    assert result["summary"]["removed_images"] == 0
    assert result["summary"]["removed_backup_sets"] == 0
    assert result["summary"].get("closed_reason")


def test_s3_staging_cleanup_uses_same_gate(tmp_path, monkeypatch):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path,
        extra_images={IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z")},
    )
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    staging = runtime / "staging"
    staging.mkdir()
    victim = staging / "old.tmp"
    victim.write_text("staging")
    old = (datetime.now(timezone.utc) - timedelta(hours=48)).timestamp()
    os.utime(victim, (old, old))
    unlinks = _record_unlinks(monkeypatch)
    docker.containers[0]["health"] = "unhealthy"
    policy = _policy(images_keep=2)
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=policy)
    assert victim.exists()
    assert unlinks == []
    assert _rm_calls(docker) == []
    assert result["summary"]["removed_temp_files"] == 0
    assert "staging_cleanup" in result["summary"]["skipped_categories"]
    assert result["summary"].get("closed_reason")
