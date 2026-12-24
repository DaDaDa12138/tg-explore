"""Iteration 069: recoverability evidence, fail-closed deletion gates, cache governance."""
from __future__ import annotations

import json
import os
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from app.library.cache import ChunkCache, MissingPart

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
    _material_docker,
    _material_env,
    _policy,
    _run,
    _write_backup,
    _write_material_state,
    _write_secret,
)


def _rm_calls(docker):
    return [call for call in docker.calls if call[:2] == ["image", "rm"]]


def _plan_for(docker, db, data_dir, backup_dir, compose, *, policy=None):
    result = _run(docker, db, data_dir, backup_dir, compose, apply=False, policy=policy)
    return result["plan"]


# --------------------------------------------------------------------------
# R1: fail-closed image deletion gate
# --------------------------------------------------------------------------


def test_r1_empty_ledger_never_removes_images(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path,
        extra_images={
            IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z"),
            IMG_OLD2: _image(["tg-copy:old2"], created="2026-12-11T00:00:00Z"),
        },
    )
    (compose.parent / "state" / "storage-state.json").unlink()
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    plan = _plan_for(docker, db, data_dir, backup_dir, compose, policy=_policy(images_keep=2))
    assert plan["remove_images"] == []
    assert "image_ledger_issues" in plan["deletion_blocked"]
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=_policy(images_keep=2))
    assert result["summary"]["removed_images"] == 0
    assert _rm_calls(docker) == []
    assert IMG_OLD1 in docker.images and IMG_OLD2 in docker.images


def test_r1_wrong_oci_identity_blocks_removal(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path, extra_images={IMG_OLD1: _image(["tg-copy:old1"])}
    )
    docker.images[IMG_CUR]["labels"] = {
        "org.opencontainers.image.title": "tg-copy",
        "org.opencontainers.image.version": "9.9.9",
        "org.opencontainers.image.revision": "deadbeef",
    }
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    plan = _plan_for(docker, db, data_dir, backup_dir, compose, policy=_policy(images_keep=2))
    assert plan["remove_images"] == []
    assert "image_ledger_issues" in plan["deletion_blocked"]
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=_policy(images_keep=2))
    assert result["summary"]["removed_images"] == 0
    assert _rm_calls(docker) == []


def test_r1_current_container_mismatch_blocks_removal(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path, extra_images={IMG_OLD1: _image(["tg-copy:old1"])}
    )
    docker.containers[0]["image_id"] = IMG_RB
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    plan = _plan_for(docker, db, data_dir, backup_dir, compose, policy=_policy(images_keep=2))
    assert plan["remove_images"] == []
    assert "image_ledger_issues" in plan["deletion_blocked"]
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=_policy(images_keep=2))
    assert result["summary"]["removed_images"] == 0
    assert _rm_calls(docker) == []


def test_r1_partial_inventory_blocks_removal(tmp_path):
    class BrokenDocker(FakeDocker):
        def run_result(self, args, *, timeout: float = 30.0):
            if args[:2] == ["system", "df"]:
                return 1, "", "daemon unavailable"
            return super().run_result(args, timeout=timeout)

    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path, extra_images={IMG_OLD1: _image(["tg-copy:old1"])}
    )
    broken = BrokenDocker(
        images=docker.images,
        containers=docker.containers,
        compose_images=docker.compose_images,
        current=docker.current,
    )
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    plan = _plan_for(broken, db, data_dir, backup_dir, compose, policy=_policy(images_keep=2))
    assert plan["remove_images"] == []
    assert "image_ledger_issues" in plan["deletion_blocked"]
    result = _run(broken, db, data_dir, backup_dir, compose, apply=True, policy=_policy(images_keep=2))
    assert result["summary"]["removed_images"] == 0
    assert _rm_calls(broken) == []


def test_r1_foreign_tag_and_stopped_container_are_protected(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path,
        extra_images={
            IMG_OLD1: _image(["tg-copy:old1", "someoneelse:latest"]),
            IMG_OLD2: _image(["tg-copy:old2"]),
        },
    )
    docker.containers.append(
        {"id": "c2", "image_id": IMG_OLD2, "image_ref": "tg-copy:old2", "state": "exited"}
    )
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    plan = _plan_for(docker, db, data_dir, backup_dir, compose, policy=_policy(images_keep=2))
    assert plan["remove_images"] == []
    protected = plan["remove_images_protected"]
    reasons_old1 = protected[IMG_OLD1]
    reasons_old2 = protected[IMG_OLD2]
    assert "foreign_tag" in reasons_old1
    assert "container_reference" in reasons_old2
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=_policy(images_keep=2))
    assert result["summary"]["removed_images"] == 0
    assert _rm_calls(docker) == []


def test_r1_restore_set_source_image_is_protected(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path,
        extra_images={
            IMG_OLD1: _image(["tg-copy:old1"]),
            IMG_OLD2: _image(["tg-copy:old2"]),
            IMG_OLD3: _image(["tg-copy:old3"]),
        },
    )
    # A verified restore set whose source image is an otherwise-removable tag.
    _write_backup(
        backup_dir, db, "tgcopy-old1.db", created=_fresh_stamp(), complete=True, image_id=IMG_OLD1
    )
    plan = _plan_for(docker, db, data_dir, backup_dir, compose, policy=_policy(images_keep=2))
    planned_ids = [item["id"] for item in plan["remove_images"]]
    assert IMG_OLD1 not in planned_ids
    assert sorted(planned_ids) == sorted([IMG_OLD2, IMG_OLD3])
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=_policy(images_keep=2))
    assert result["summary"]["removed_images"] == 2
    assert IMG_OLD1 in docker.images and IMG_OLD2 not in docker.images and IMG_OLD3 not in docker.images
    for call in _rm_calls(docker):
        assert call == ["image", "rm", call[2]]
        assert call[2] in (IMG_OLD2, IMG_OLD3)
        assert "-f" not in call and "--force" not in call


def test_r1_missing_rollback_image_blocks_removal(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path, extra_images={IMG_OLD1: _image(["tg-copy:old1"])}
    )
    _write_material_state(compose, rollback=IMG_OLD2)
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    plan = _plan_for(docker, db, data_dir, backup_dir, compose, policy=_policy(images_keep=2))
    assert plan["remove_images"] == []
    assert "image_ledger_issues" in plan["deletion_blocked"]
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=_policy(images_keep=2))
    assert result["summary"]["removed_images"] == 0
    assert _rm_calls(docker) == []


def test_r1_positive_case_deletes_only_allowed_image(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path,
        extra_images={
            IMG_OLD1: _image(["tg-copy:old1"], created="2026-12-10T00:00:00Z"),
            IMG_OLD2: _image(["tg-copy:old2"], created="2026-12-11T00:00:00Z"),
        },
    )
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=_policy(images_keep=2))
    assert result["summary"]["removed_images"] == 2
    assert len(_rm_calls(docker)) == 2
    removed = sorted(call[2] for call in _rm_calls(docker))
    assert removed == sorted([IMG_OLD1, IMG_OLD2])
    for call in _rm_calls(docker):
        assert call == ["image", "rm", call[2]]
    assert IMG_CUR in docker.images and IMG_RB in docker.images
    assert IMG_OLD1 not in docker.images and IMG_OLD2 not in docker.images


# --------------------------------------------------------------------------
# R2: material verification (DB + secret + compose + image)
# --------------------------------------------------------------------------


def _scan(backup_dir, docker, policy=None):
    return sm.scan_backups(backup_dir, policy or _policy(), docker=docker, service="tg-copy")


def test_r2_material_verified_restore_set_counts(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    scan = _scan(backup_dir, docker)
    item = scan["verified"][0]
    assert item["material_status"] == "material_verified"
    assert item["restore_complete"] is True
    assert item["restore_set_id"].startswith("rs-")


def test_r2_dummy_key_invalidates_restore_set(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    _write_backup(
        backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True, secret="0" * 96
    )
    scan = _scan(backup_dir, docker)
    assert scan["verified"] == []
    item = scan["sets"][0]
    assert item["kind"] == "invalid"
    assert item["material_status"] == "failed"
    assert item["restore_complete"] is False


def test_r2_compose_pointing_elsewhere_invalidates_set(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    destination, _manifest = _write_backup(
        backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True
    )
    manifest_path = sm._manifest_path(destination)
    manifest = json.loads(manifest_path.read_text())
    compose_copy = destination.with_name(manifest["compose_copy_file"])
    compose_copy.write_text('services:\n  tg-copy:\n    image: "tg-copy:unrelated"\n')
    os.chmod(compose_copy, 0o600)
    new_sha = sm._sha256(compose_copy)
    manifest["compose_copy_sha256"] = new_sha
    manifest["compose_copy_bytes"] = compose_copy.stat().st_size
    manifest["compose_binding"]["compose_sha256"] = new_sha
    manifest_path.write_text(json.dumps(manifest))
    scan = _scan(backup_dir, docker)
    item = scan["sets"][0]
    assert item["kind"] == "invalid"
    assert "material_verification_failed" in item["reasons"]
    assert item["restore_complete"] is False


def test_r2_missing_secret_sha_in_manifest_rejected(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    destination, _manifest = _write_backup(
        backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True
    )
    manifest_path = sm._manifest_path(destination)
    manifest = json.loads(manifest_path.read_text())
    manifest["secret_copy_sha256"] = ""
    manifest_path.write_text(json.dumps(manifest))
    scan = _scan(backup_dir, docker)
    assert scan["verified"] == []
    item = scan["sets"][0]
    assert item["kind"] == "invalid"
    assert "secret_copy_sha256_missing" in item["reasons"]


def test_r2_nonexistent_rollback_image_not_restore_complete(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    destination, _manifest = _write_backup(
        backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True
    )
    manifest_path = sm._manifest_path(destination)
    manifest = json.loads(manifest_path.read_text())
    manifest["target_rollback"]["image_id"] = "sha256:" + "f" * 64
    manifest["rollback_image_id"] = "sha256:" + "f" * 64
    manifest_path.write_text(json.dumps(manifest))
    scan = _scan(backup_dir, docker)
    assert scan["verified"] == []
    item = scan["sets"][0]
    assert item["kind"] == "invalid"
    assert item["material_status"] == "failed"
    assert item["restore_complete"] is False


def test_r2_missing_source_image_is_db_verified_only(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    docker.images.pop(IMG_CUR)
    scan = _scan(backup_dir, docker)
    item = scan["sets"][0]
    assert item["kind"] == "verified"
    assert item["material_status"] == "db_verified"
    assert item["restore_complete"] is False
    assert "image_missing" in item["material_evidence"]["reasons"]


def test_r2_v1_manifest_is_db_verified_only(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    destination, _manifest = _write_backup(
        backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True
    )
    manifest_path = sm._manifest_path(destination)
    manifest = json.loads(manifest_path.read_text())
    manifest["schema"] = sm.MANIFEST_SCHEMA_V1
    manifest_path.write_text(json.dumps(manifest))
    scan = _scan(backup_dir, docker)
    item = scan["sets"][0]
    assert item["kind"] == "verified"
    assert item["material_status"] == "db_verified"
    assert item["restore_complete"] is False


def test_r2_compose_not_pinned_is_db_verified_only(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    destination, _manifest = _write_backup(
        backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True
    )
    manifest_path = sm._manifest_path(destination)
    manifest = json.loads(manifest_path.read_text())
    compose_copy = destination.with_name(manifest["compose_copy_file"])
    compose_copy.write_text('services:\n  tg-copy:\n    image: "tg-copy:cur"\n')
    os.chmod(compose_copy, 0o600)
    new_sha = sm._sha256(compose_copy)
    manifest["compose_copy_sha256"] = new_sha
    manifest["compose_copy_bytes"] = compose_copy.stat().st_size
    manifest["compose_binding"]["compose_sha256"] = new_sha
    manifest_path.write_text(json.dumps(manifest))
    scan = _scan(backup_dir, docker)
    item = scan["sets"][0]
    assert item["kind"] == "verified"
    assert item["material_status"] == "db_verified"
    assert item["restore_complete"] is False
    assert "compose_not_pinned" in item["material_evidence"]["reasons"]


def test_r2_secret_pairing_requires_real_key_and_sqlite(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    destination, _manifest = _write_backup(
        backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True
    )
    assert sm._verify_secret_pairing(destination, SECRET) == ("ok", "fernet_hmac_match")
    state, why = sm._verify_secret_pairing(destination, "f" * 96)
    assert state == "mismatch"
    assert why == "fernet_hmac_mismatch"
    assert sm._verify_secret_pairing(destination, "short")[0] == "mismatch"


def test_r2_material_verification_without_docker_is_db_verified(tmp_path):
    db, data_dir, backup_dir, runtime, compose, _docker = _material_env(tmp_path)
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    scan = sm.scan_backups(backup_dir, _policy(), docker=None, service="tg-copy")
    item = scan["sets"][0]
    assert item["kind"] == "verified"
    assert item["material_status"] == "db_verified"
    assert item["restore_complete"] is False


# --------------------------------------------------------------------------
# R4: gates, create failure, RPO, scan failure, interruption
# --------------------------------------------------------------------------


def test_r4_no_destructive_category_without_restore_sets(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path, extra_images={IMG_OLD1: _image(["tg-copy:old1"])}
    )
    # No restore set at all: even with min=0 the RPO gate closes destructive work.
    plan = _plan_for(docker, db, data_dir, backup_dir, compose, policy=_policy(images_keep=2))
    assert plan["remove_images"] == []
    assert plan["remove_backup_sets"] == []
    assert "restore_rpo_exceeded" in plan["deletion_blocked"]


def test_r4_create_failure_keeps_all_destructive_categories_closed(tmp_path, monkeypatch):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path, extra_images={IMG_OLD1: _image(["tg-copy:old1"])}
    )
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)
    # RPO fresh, but simulate a failing backup creation after planning.
    calls = {"n": 0}

    def boom(*args, **kwargs):
        calls["n"] += 1
        raise sm.StorageError("backup_create_failed")

    monkeypatch.setattr(sm, "create_backup_set", boom)
    policy = _policy(images_keep=2, backup_min_restore_sets=2)
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=policy)
    assert result["summary"]["removed_images"] == 0
    assert result["summary"]["removed_backup_sets"] == 0
    assert "image_removal" in result["summary"]["skipped_categories"]
    assert "backup_removal" in result["summary"]["skipped_categories"]
    assert _rm_calls(docker) == []
    assert calls["n"] >= 1


def test_r4_old_restore_set_blocks_deletion_until_refreshed(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path, extra_images={IMG_OLD1: _image(["tg-copy:old1"])}
    )
    old = (datetime.now(timezone.utc) - timedelta(hours=30)).isoformat()
    _write_backup(backup_dir, db, "tgcopy-old.db", created=old, complete=True)
    plan = _plan_for(docker, db, data_dir, backup_dir, compose, policy=_policy(images_keep=2))
    assert plan["remove_images"] == []
    assert "restore_rpo_exceeded" in plan["deletion_blocked"]
    # Dry-run asks for a fresh restore set.
    assert plan["create_restore_sets"] >= 1


def test_r4_backup_scan_incomplete_blocks_deletion(tmp_path, monkeypatch):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path, extra_images={IMG_OLD1: _image(["tg-copy:old1"])}
    )
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)

    def incomplete(*args, **kwargs):
        return {
            "sets": [],
            "verified": [],
            "legacy_sets": 0,
            "legacy_bytes": 0,
            "managed_bytes": 0,
            "total_bytes": 0,
            "orphan_manifests": 0,
            "scan_complete": False,
        }

    monkeypatch.setattr(sm, "scan_backups", incomplete)
    plan = _plan_for(docker, db, data_dir, backup_dir, compose, policy=_policy(images_keep=2))
    assert plan["remove_images"] == []
    assert "backup_scan_incomplete" in plan["deletion_blocked"]


def test_r4_backup_removal_reverifies_hash_and_manifest(tmp_path, monkeypatch):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path, extra_images={IMG_OLD1: _image(["tg-copy:old1"])}
    )
    # Three fresh material-verified sets; keep=2, min=2 → one is removable.
    _write_backup(backup_dir, db, "tgcopy-a.db", created="2026-12-20T00:00:00Z", complete=True)
    _write_backup(backup_dir, db, "tgcopy-b.db", created="2026-12-21T00:00:00Z", complete=True)
    _write_backup(backup_dir, db, "tgcopy-c.db", created=_fresh_stamp(), complete=True)
    seen = []
    original = sm.scan_backups

    def spy(*args, **kwargs):
        seen.append(kwargs.get("verify_hash", True))
        return original(*args, **kwargs)

    monkeypatch.setattr(sm, "scan_backups", spy)
    policy = _policy(images_keep=2, backup_keep=2, backup_min_restore_sets=2)
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=policy)
    assert result["summary"]["removed_backup_sets"] == 1
    assert seen and all(seen), "destructive scan must never use verify_hash=False"
    assert not (backup_dir / "tgcopy-a.db").exists()


def test_r4_post_create_rescan_blocks_when_created_set_not_material(tmp_path, monkeypatch):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(
        tmp_path, extra_images={IMG_OLD1: _image(["tg-copy:old1"])}
    )
    _write_backup(backup_dir, db, "tgcopy-fresh.db", created=_fresh_stamp(), complete=True)

    # Make the created restore set non-material by corrupting the compose copy
    # right after creation; the post-create re-scan must close destructive work.
    original = sm.create_backup_set

    def corrupting_create(*args, **kwargs):
        destination, manifest = original(*args, **kwargs)
        compose_copy = destination.with_name(manifest["compose_copy_file"])
        compose_copy.write_text('services:\n  tg-copy:\n    image: "tg-copy:other"\n')
        os.chmod(compose_copy, 0o600)
        return destination, manifest

    monkeypatch.setattr(sm, "create_backup_set", corrupting_create)
    policy = _policy(images_keep=2, backup_min_restore_sets=2)
    result = _run(docker, db, data_dir, backup_dir, compose, apply=True, policy=policy)
    assert result["summary"]["removed_images"] == 0
    assert result["summary"]["removed_backup_sets"] == 0
    assert _rm_calls(docker) == []
    assert "image_removal" in result["summary"]["skipped_categories"]


# --------------------------------------------------------------------------
# R3: deploy captures the previous (source) compose before switching
# --------------------------------------------------------------------------


def test_r3_deploy_backup_pins_previous_image_in_restore_compose(tmp_path, monkeypatch):
    import deploy_app
    from test_ops_deploy_app import (
        _deploy_run_switching_container,
        _integration_fixture,
        _permissive_policy,
    )

    db, data_dir, runtime, compose, docker = _integration_fixture(tmp_path)
    calls = []
    monkeypatch.setattr(
        deploy_app, "_run", _deploy_run_switching_container(calls, docker, images="tg-copy:new")
    )
    monkeypatch.setattr(deploy_app, "_RunDocker", lambda *, dry_run: docker)
    old_id = "sha256:" + "c" * 64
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
    manifest_path = next((data_dir / "backups").glob("tgcopy-pre-deploy-*.manifest.json"))
    manifest = json.loads(manifest_path.read_text())
    assert manifest["source_deployment"]["image_id"] == old_id
    assert manifest["deployment_status"] == "deployed"
    compose_copy = manifest_path.with_name(manifest["compose_copy_file"])
    pinned = sm._compose_service_image(compose_copy.read_text(), "tg-copy")
    assert pinned == old_id, "restore compose must pin the pre-deploy image, not the candidate"
    assert sm._compose_service_image(compose.read_text(), "tg-copy") == "tg-copy:new"
    # The captured set must verify as a real restore set of the previous deployment.
    scan = sm.scan_backups(data_dir / "backups", _policy(), docker=docker, service="tg-copy")
    deployed = [s for s in scan["verified"] if s.get("manifest_status") == "deployed"]
    assert deployed and deployed[0]["material_status"] == "material_verified"
    assert deployed[0]["restore_complete"] is True


# --------------------------------------------------------------------------
# Cache governance
# --------------------------------------------------------------------------


def _chunk(index: int, size: int = 64) -> bytes:
    return bytes([65 + (index % 20)]) * size


def _cache(tmp_path, **kwargs):
    defaults = dict(max_bytes=1024, chunk_bytes=64, min_free_bytes=0, guard_reserve_bytes=0)
    defaults.update(kwargs)
    return ChunkCache(tmp_path / "cache", **defaults)


async def _put(cache, idx, size=64):
    data = _chunk(idx, size)

    async def loader():
        return data

    return await cache.get(
        library_id=1, sha256="a" * 64, part_idx=0, chunk_idx=idx, loader=loader, expected=len(data)
    )


@pytest.mark.asyncio
async def test_cache_enforce_watermark_evicts_to_low_and_counts_bytes(tmp_path):
    cache = _cache(
        tmp_path,
        max_bytes=1024,
        mode="enforce",
        high_watermark_bytes=256,
        low_watermark_bytes=128,
        status_path=tmp_path / "status.json",
        status_interval_seconds=0,
    )
    for idx in range(5):
        await _put(cache, idx)
    stats = cache.stats()
    assert stats["bytes"] <= 256
    assert stats["chunks"] <= 4
    assert stats["evictions"] >= 1
    assert stats["evictions_bytes"] > 0
    assert stats["last_action"] == "evict"
    payload = json.loads((tmp_path / "status.json").read_text())
    assert payload["schema"] == "tgcopy-cache-governance-1"
    assert payload["mode"] == "enforce"
    assert payload["high_watermark_bytes"] == 256
    assert payload["low_watermark_bytes"] == 128


@pytest.mark.asyncio
async def test_cache_report_only_records_would_evict_without_eviction(tmp_path):
    cache = _cache(
        tmp_path, max_bytes=1024, mode="report_only", high_watermark_bytes=128, low_watermark_bytes=64
    )
    for idx in range(6):
        await _put(cache, idx)
    stats = cache.stats()
    assert stats["would_evict_bytes"] > 0
    assert stats["bytes"] > 128  # report_only does not enforce the high watermark
    assert stats["mode"] == "report_only"


@pytest.mark.asyncio
async def test_cache_lease_protects_chunk_from_eviction_and_releases(tmp_path):
    cache = _cache(
        tmp_path, max_bytes=1024, mode="enforce", high_watermark_bytes=128, low_watermark_bytes=64
    )
    await _put(cache, 0)
    path = cache.path_for(library_id=1, sha256="a" * 64, part_idx=0, chunk_idx=0)
    async with cache.lease_path(path):
        assert path.exists()
        for idx in range(1, 4):
            await _put(cache, idx)
        assert path.exists(), "leased chunk must not be evicted"
        active, pinned = cache.lease_counts()
        assert active == 1 and pinned == 64
    active, _pinned = cache.lease_counts()
    assert active == 0
    # After release the chunk is evictable again.
    for idx in range(4, 8):
        await _put(cache, idx)
    assert not path.exists()


@pytest.mark.asyncio
async def test_cache_all_pinned_stops_new_writes_and_bypasses(tmp_path):
    cache = _cache(
        tmp_path, max_bytes=1024, mode="enforce", high_watermark_bytes=128, low_watermark_bytes=64
    )
    await _put(cache, 0)
    paths = [
        cache.path_for(library_id=1, sha256="a" * 64, part_idx=0, chunk_idx=i) for i in range(2)
    ]
    async with cache.lease_path(paths[0]):
        await _put(cache, 1)
        async with cache.lease_path(paths[1]):
            await _put(cache, 2)
            stats = cache.stats()
            assert stats["skip_reason"] == "all_pinned"
            assert stats["bypass_reasons"].get("all_pinned", 0) >= 1
            assert stats["bytes"] <= 128
            assert stats["chunks"] == 2


@pytest.mark.asyncio
async def test_cache_ttl_evicts_expired_before_admission(tmp_path):
    cache = _cache(
        tmp_path,
        max_bytes=1024,
        mode="enforce",
        high_watermark_bytes=192,
        low_watermark_bytes=128,
        ttl_seconds=60,
    )
    await _put(cache, 0)
    old = cache.path_for(library_id=1, sha256="a" * 64, part_idx=0, chunk_idx=0)
    old_time = time.time() - 3600
    os.utime(old, (old_time, old_time))
    await _put(cache, 1)
    await _put(cache, 2)
    await _put(cache, 3)
    stats = cache.stats()
    assert not old.exists(), "expired chunk must be evicted first"
    assert stats["bytes"] <= 192


@pytest.mark.asyncio
async def test_cache_oversized_and_short_loader_never_cached(tmp_path):
    cache = _cache(tmp_path, max_bytes=128, mode="enforce", high_watermark_bytes=128)
    await _put(cache, 0, size=64)
    oversized = _chunk(1, 256)

    async def big_loader():
        return oversized

    data = await cache.get(
        library_id=1, sha256="a" * 64, part_idx=0, chunk_idx=1, loader=big_loader, expected=256
    )
    assert data == oversized
    assert cache.stats()["bypass_reasons"].get("oversized", 0) == 1
    assert cache.stats()["bytes"] == 64

    async def short_loader():
        return b"x"

    with pytest.raises(MissingPart):
        await cache.get(
            library_id=1, sha256="a" * 64, part_idx=0, chunk_idx=2, loader=short_loader, expected=64
        )
    assert not cache.path_for(library_id=1, sha256="a" * 64, part_idx=0, chunk_idx=2).exists()


@pytest.mark.asyncio
async def test_cache_symlink_at_cache_path_is_not_served(tmp_path):
    cache = _cache(tmp_path, max_bytes=1024, mode="enforce", high_watermark_bytes=1024)
    target = tmp_path / "secret.bin"
    target.write_bytes(_chunk(0, 64))
    path = cache.path_for(library_id=1, sha256="a" * 64, part_idx=0, chunk_idx=0)
    path.parent.mkdir(parents=True, exist_ok=True)
    os.symlink(target, path)

    async def loader():
        return _chunk(0, 64)

    data = await cache.get(
        library_id=1, sha256="a" * 64, part_idx=0, chunk_idx=0, loader=loader, expected=64
    )
    assert data == _chunk(0, 64)
    assert cache.misses == 1 and cache.hits == 0


def test_cache_status_contract_read_by_storage_maintenance(tmp_path):
    db, data_dir, backup_dir, runtime, compose, docker = _material_env(tmp_path)
    now = datetime.now(timezone.utc)
    status = {
        "schema": sm.CACHE_STATUS_SCHEMA,
        "generated_at": now.isoformat(),
        "mode": "enforce",
        "high_watermark_bytes": 2 * 1024**3,
        "low_watermark_bytes": 1610612736,
        "bytes": 3 * 1024**3,
        "chunks": 3,
        "active_leases": 0,
        "pinned_bytes": 0,
        "ttl_seconds": 1209600,
        "expired_chunks": 0,
        "evictions": 0,
        "evictions_bytes": 0,
        "bypasses": 0,
        "bypass_reasons": {},
        "last_action": "none",
        "skip_reason": "",
    }
    (runtime / "library-cache-status.json").write_text(json.dumps(status))
    parsed = sm._read_cache_governance(data_dir, now)
    assert parsed is not None and parsed["mode"] == "enforce"
    policy = sm.Policy()
    assert sm._cache_action(parsed, status["bytes"], policy) == "evict"
    status["mode"] = "report_only"
    (runtime / "library-cache-status.json").write_text(json.dumps(status))
    parsed = sm._read_cache_governance(data_dir, now)
    assert sm._cache_action(parsed, status["bytes"], policy) == "report_only"
    status["skip_reason"] = "all_pinned"
    (runtime / "library-cache-status.json").write_text(json.dumps(status))
    parsed = sm._read_cache_governance(data_dir, now)
    assert sm._cache_action(parsed, status["bytes"], policy) == "protected"


def test_inventory_retention_and_outside_retention_classification(tmp_path):
    import storage_ledger

    managed = tmp_path / "managed"
    managed.mkdir()
    for name in ("tgcopy-a.db", "tgcopy-b.db", "tgcopy-c.db"):
        (managed / name).write_bytes(b"x" * 16)
    sets = {
        "tgcopy-a.db": {"kind": "verified", "restore_complete": False},
        "tgcopy-b.db": {"kind": "verified", "restore_complete": False},
        "tgcopy-c.db": {"kind": "verified", "restore_complete": True},
    }
    inv = storage_ledger.inventory_backups(
        roots=[{"id": "managed", "path": managed, "role": "managed"}],
        sets_by_name=sets,
        retained_names={"tgcopy-a.db"},
        protected_names={"tgcopy-c.db"},
    )
    by_path = {item["relative_path"]: item for item in inv["items"]}
    assert by_path["tgcopy-a.db"]["classification"] == storage_ledger.CLASS_MANUAL
    assert by_path["tgcopy-a.db"]["reason"] == "verified_set_within_retention"
    assert by_path["tgcopy-b.db"]["classification"] == storage_ledger.CLASS_SAFE
    assert by_path["tgcopy-b.db"]["action"] == "eligible_for_policy_removal"
    assert by_path["tgcopy-c.db"]["classification"] == storage_ledger.CLASS_PROTECTED
