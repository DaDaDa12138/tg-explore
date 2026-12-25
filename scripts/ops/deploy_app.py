#!/usr/bin/env python3
"""Deploy a tg-copy image only after a verified SQLite backup.

This is the production entry point for application updates. A missing,
unreadable or inconsistent backup stops the compose update before the running
container changes. The backup is one part of the release transaction; it is
not a cross-system snapshot of Telegram, marker or guard state.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backup_sqlite
import storage_maintenance


class _RunDocker:
    """Storage-maintenance docker adapter backed by deploy_app._run."""

    def __init__(self, *, dry_run: bool) -> None:
        self.dry_run = dry_run

    def run_result(self, args: list[str], *, timeout: float = 30.0):
        try:
            proc = _run(["docker", *args], dry_run=self.dry_run)
        except subprocess.CalledProcessError as exc:
            return exc.returncode, exc.stdout or "", exc.stderr or ""
        return proc.returncode, proc.stdout or "", proc.stderr or ""

    def run(self, args: list[str], *, timeout: float = 30.0) -> str:
        rc, stdout, stderr = self.run_result(args, timeout=timeout)
        if rc != 0:
            raise storage_maintenance.DockerError(
                f"docker {args[0]} failed rc={rc}: {stderr.strip()[:240]}"
            )
        return stdout


def _run(command: list[str], *, dry_run: bool = False) -> subprocess.CompletedProcess[str]:
    if dry_run:
        return subprocess.CompletedProcess(command, 0, "", "")
    return subprocess.run(command, check=True, text=True, capture_output=True)


def _inspect_image(image: str, service: str, *, dry_run: bool) -> dict[str, str]:
    """Return the local immutable image identity and OCI labels for a candidate."""
    if dry_run:
        return {"id": "", "ref": image, "version": "", "revision": "", "title": service}
    proc = _run(["docker", "image", "inspect", image])
    try:
        payload = json.loads(proc.stdout or "[]")
    except json.JSONDecodeError as exc:
        raise RuntimeError(f"docker image inspect returned invalid JSON: {exc}") from exc
    if not isinstance(payload, list) or len(payload) != 1:
        raise RuntimeError("docker image inspect must resolve exactly one image")
    entry = payload[0]
    image_id = str(entry.get("Id") or "")
    if not image_id.startswith("sha256:"):
        raise RuntimeError(f"candidate image has no immutable id: {image_id!r}")
    labels = ((entry.get("Config") or {}).get("Labels")) or {}
    title = str(labels.get("org.opencontainers.image.title") or "")
    version = str(labels.get("org.opencontainers.image.version") or "")
    revision = str(labels.get("org.opencontainers.image.revision") or "")
    if title != service:
        raise RuntimeError(f"candidate image title={title!r}, expected {service!r}")
    if not version or not revision:
        raise RuntimeError("candidate image is missing version/revision labels")
    return {"id": image_id, "ref": image, "version": version, "revision": revision, "title": title}


def _compose_images(compose: Path, *, dry_run: bool) -> list[str]:
    result = _run(
        ["docker", "compose", "-f", str(compose), "config", "--images"],
        dry_run=dry_run,
    )
    return [line.strip() for line in (result.stdout or "").splitlines() if line.strip()]


def _active_jobs(db: Path) -> int:
    if not db.is_file():
        raise FileNotFoundError(db)
    conn = sqlite3.connect(f"file:{db}?mode=ro", uri=True)
    try:
        exists = conn.execute(
            "select 1 from sqlite_master where type='table' and name='library_jobs'"
        ).fetchone()
        if not exists:
            return 0
        return int(
            conn.execute(
                "select count(*) from library_jobs where status in ('queued','running','pending')"
            ).fetchone()[0]
        )
    finally:
        conn.close()


def _container_id(compose: Path, service: str, *, dry_run: bool) -> str:
    result = _run(
        ["docker", "compose", "-f", str(compose), "ps", "-q", service],
        dry_run=dry_run,
    )
    if dry_run:
        return ""
    container = (result.stdout or "").strip().splitlines()
    if len(container) != 1 or not container[0]:
        raise RuntimeError(f"compose service {service!r} did not resolve to one container")
    return container[0]


def _wait_healthy(container: str, timeout: float, *, dry_run: bool) -> str:
    if dry_run:
        return "dry-run"
    deadline = time.monotonic() + timeout
    last = "unknown"
    while True:
        result = _run(
            [
                "docker",
                "inspect",
                "--format",
                "{{.State.Status}} {{if .State.Health}}{{.State.Health.Status}}{{else}}none{{end}}",
                container,
            ]
        )
        last = (result.stdout or "").strip()
        status, _, health = last.partition(" ")
        if status == "running" and health in {"healthy", "none"}:
            return last
        if status in {"exited", "dead"}:
            raise RuntimeError(f"container {container} stopped during startup: {last}")
        if time.monotonic() >= deadline:
            raise RuntimeError(f"container {container} not healthy within {timeout:.0f}s: {last}")
        time.sleep(1.0)


def deploy(
    *,
    compose: Path,
    db: Path,
    backup_dir: Path,
    image: str,
    service: str,
    expected_revision: str | None = None,
    expected_image_id: str | None = None,
    allow_active_jobs: bool = False,
    health_timeout: float = 60.0,
    dry_run: bool = False,
    policy_path: Path | None = None,
    post_deploy_maintenance: bool = True,
    state_dir: Path | None = None,
) -> dict[str, object]:
    if not compose.is_file():
        raise FileNotFoundError(compose)
    state_dir = Path(state_dir) if state_dir is not None else compose.parent / "state"
    try:
        app_gid = db.stat().st_gid
    except OSError:
        app_gid = None
    try:
        lock_fd = storage_maintenance.acquire_state_lock(state_dir, create=True, gid=app_gid)
    except storage_maintenance.LockUnavailable as exc:
        raise RuntimeError(f"another deployment or maintenance holds the lock in {state_dir}") from exc
    try:
        try:
            storage_maintenance._ensure_state_dir(backup_dir, gid=app_gid)
        except storage_maintenance.StorageError:
            raise
        try:
            cache_telemetry = storage_maintenance.ensure_cache_telemetry_dir(db.parent)
        except Exception as exc:  # pragma: no cover - defensive
            cache_telemetry = {"ok": False, "created": False, "error": type(exc).__name__}
        candidate = _inspect_image(image, service, dry_run=dry_run)
        if expected_image_id and not dry_run and candidate["id"] != expected_image_id:
            raise RuntimeError(
                f"candidate image id={candidate['id']!r}, expected {expected_image_id!r}"
            )
        images = _compose_images(compose, dry_run=dry_run)
        if not dry_run and image not in images:
            raise RuntimeError(
                f"compose does not select requested image {image!r}; images={images!r}"
            )

        active = _active_jobs(db)
        if active and not allow_active_jobs:
            raise RuntimeError(
                f"{active} library job(s) are queued/running; drain them or pass --allow-active-jobs"
            )

        policy = storage_maintenance.Policy.load(policy_path)
        docker = _RunDocker(dry_run=dry_run)
        previous = None
        admission: dict[str, object] | None = None
        if not dry_run:
            previous = storage_maintenance.current_deployment(docker, compose, service)
            admission = storage_maintenance.assert_disk_admission(
                compose=compose, db=db, image=image, docker=docker, policy=policy
            )
            print(json.dumps({"admission": admission}, ensure_ascii=False), flush=True)

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        destination = backup_dir / f"tgcopy-pre-deploy-{stamp}.db"
        counter = 2
        while destination.exists():
            destination = backup_dir / f"tgcopy-pre-deploy-{stamp}-{counter}.db"
            counter += 1
        manifest_path: Path | None = None
        if not dry_run:
            result = backup_sqlite.backup(db, destination)
            if result.get("integrity") != "ok":
                raise RuntimeError(f"backup integrity={result.get('integrity')!r}")
            if not result.get("revision"):
                raise RuntimeError("backup has no alembic revision")
            if expected_revision and result.get("revision") != expected_revision:
                raise RuntimeError(
                    f"backup revision={result.get('revision')!r}, expected {expected_revision!r}"
                )
            if int(result.get("files") or 0) <= 0:
                raise RuntimeError("backup has no library files")
            print(json.dumps({"backup": result}, ensure_ascii=False), flush=True)
            _destination, manifest_path = storage_maintenance.begin_backup_manifest(
                result,
                backup_dir=backup_dir,
                data_dir=db.parent,
                previous=previous,
                compose=compose,
                service=service,
            )
        else:
            result = {"destination": str(destination), "dry_run": True}

        try:
            _run(
                ["docker", "compose", "-f", str(compose), "up", "-d", "--no-deps", service],
                dry_run=dry_run,
            )
            container = _container_id(compose, service, dry_run=dry_run)
            health = _wait_healthy(container, health_timeout, dry_run=dry_run)
        except BaseException:
            if manifest_path is not None:
                try:
                    storage_maintenance.finalize_backup_manifest(
                        manifest_path, status="failed", new_image=None, new_revision=None
                    )
                except Exception as exc:
                    print(f"manifest finalize failed: {exc}", file=sys.stderr, flush=True)
            raise

        maintenance: dict[str, object] | None = None
        if not dry_run:
            new_image = storage_maintenance.image_facts(docker, image)
            new_revision = storage_maintenance.current_revision(db)
            if not new_revision:
                if manifest_path is not None:
                    storage_maintenance.finalize_backup_manifest(
                        manifest_path, status="failed", new_image=new_image, new_revision=None
                    )
                raise RuntimeError("post-deploy database revision is unreadable")
            storage_maintenance.finalize_backup_manifest(
                manifest_path,
                status="deployed",
                new_image=new_image,
                new_revision=new_revision,
            )
            storage_maintenance.record_deployment_state(
                state_dir / "storage-state.json",
                new_image=new_image,
                previous=previous,
                new_revision=new_revision,
                backup_file=destination.name,
            )
            if post_deploy_maintenance:
                try:
                    outcome = storage_maintenance.run_maintenance(
                        compose=compose,
                        db=db,
                        backup_dir=backup_dir,
                        data_dir=db.parent,
                        state_dir=state_dir,
                        mode="post-deploy",
                        apply=True,
                        service=service,
                        policy=policy,
                        docker=docker,
                        lock_held=True,
                    )
                    maintenance = {
                        "ok": bool(outcome.get("ok")),
                        "status": (outcome.get("status") or {}).get("status"),
                        "summary": outcome.get("summary"),
                        "error": outcome.get("error"),
                    }
                except Exception as exc:
                    maintenance = {"ok": False, "error": str(exc)[:240]}
        return {
            "image": image,
            "service": service,
            "container": container,
            "health": health,
            "backup": result,
            "admission": admission,
            "maintenance": maintenance,
            "dry_run": dry_run,
            "state_dir": str(state_dir),
            "candidate_image": candidate,
            "cache_telemetry": cache_telemetry,
        }
    finally:
        storage_maintenance.release_state_lock(lock_fd)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--compose", type=Path, required=True)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--backup-dir", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--service", default="tg-copy")
    parser.add_argument("--expected-revision")
    parser.add_argument("--expected-image-id", help="require the candidate image to resolve to this sha256 id")
    parser.add_argument("--allow-active-jobs", action="store_true")
    parser.add_argument("--health-timeout", type=float, default=60.0)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--policy", type=Path)
    parser.add_argument("--state-dir", type=Path, help="trusted operator state directory (default: <compose dir>/state)")
    parser.add_argument("--skip-post-deploy-maintenance", action="store_true")
    parser.add_argument("--yes", action="store_true", help="required for a real deployment")
    args = parser.parse_args(argv)
    if not args.dry_run and not args.yes:
        print("deploy refused: pass --yes after reviewing the image and backup path", file=sys.stderr)
        return 2
    try:
        result = deploy(
            compose=args.compose,
            db=args.db,
            backup_dir=args.backup_dir,
            image=args.image,
            service=args.service,
            expected_revision=args.expected_revision,
            expected_image_id=args.expected_image_id,
            allow_active_jobs=args.allow_active_jobs,
            health_timeout=args.health_timeout,
            dry_run=args.dry_run,
            policy_path=args.policy,
            post_deploy_maintenance=not args.skip_post_deploy_maintenance,
            state_dir=args.state_dir,
        )
    except Exception as exc:
        print(f"deploy failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
