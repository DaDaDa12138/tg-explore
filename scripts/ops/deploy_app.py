#!/usr/bin/env python3
"""Deploy a tg-copy image only after a verified SQLite backup.

This is the production entry point for application updates. A missing,
unreadable or inconsistent backup stops the compose update before the running
container changes. The backup is one part of the release transaction; it is
not a cross-system snapshot of Telegram, marker or guard state.
"""
from __future__ import annotations

import argparse
import fcntl
import json
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backup_sqlite


def _run(command: list[str], *, dry_run: bool = False) -> subprocess.CompletedProcess[str]:
    if dry_run:
        return subprocess.CompletedProcess(command, 0, "", "")
    return subprocess.run(command, check=True, text=True, capture_output=True)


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
    allow_active_jobs: bool = False,
    health_timeout: float = 60.0,
    dry_run: bool = False,
) -> dict[str, object]:
    if not compose.is_file():
        raise FileNotFoundError(compose)
    backup_dir.mkdir(parents=True, exist_ok=True)
    lock_path = backup_dir / ".deploy.lock"
    lock_handle = lock_path.open("a+")
    try:
        try:
            fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"another deployment holds {lock_path}") from exc

        _run(["docker", "image", "inspect", image], dry_run=dry_run)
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

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        destination = backup_dir / f"tgcopy-pre-deploy-{stamp}.db"
        if destination.exists():
            raise FileExistsError(destination)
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
        else:
            result = {"destination": str(destination), "dry_run": True}

        _run(
            ["docker", "compose", "-f", str(compose), "up", "-d", "--no-deps", service],
            dry_run=dry_run,
        )
        container = _container_id(compose, service, dry_run=dry_run)
        health = _wait_healthy(container, health_timeout, dry_run=dry_run)
        return {
            "image": image,
            "service": service,
            "container": container,
            "health": health,
            "backup": result,
            "dry_run": dry_run,
        }
    finally:
        try:
            fcntl.flock(lock_handle, fcntl.LOCK_UN)
        finally:
            lock_handle.close()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--compose", type=Path, required=True)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--backup-dir", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--service", default="tg-copy")
    parser.add_argument("--expected-revision")
    parser.add_argument("--allow-active-jobs", action="store_true")
    parser.add_argument("--health-timeout", type=float, default=60.0)
    parser.add_argument("--dry-run", action="store_true")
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
            allow_active_jobs=args.allow_active_jobs,
            health_timeout=args.health_timeout,
            dry_run=args.dry_run,
        )
    except Exception as exc:
        print(f"deploy failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
