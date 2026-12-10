#!/usr/bin/env python3
"""Deploy a tg-copy image only after a verified SQLite backup.

This is the production entry point for application updates. It deliberately
does not accept a "skip backup" flag: a missing, unreadable or inconsistent
backup must stop the compose update before the running container changes.
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import backup_sqlite


def _run(command: list[str], *, dry_run: bool = False) -> subprocess.CompletedProcess[str]:
    if dry_run:
        return subprocess.CompletedProcess(command, 0, "", "")
    return subprocess.run(command, check=True, text=True, capture_output=True)


def deploy(
    *,
    compose: Path,
    db: Path,
    backup_dir: Path,
    image: str,
    service: str,
    dry_run: bool = False,
) -> dict[str, object]:
    if not compose.is_file():
        raise FileNotFoundError(compose)
    _run(["docker", "image", "inspect", image], dry_run=dry_run)
    _run(["docker", "compose", "-f", str(compose), "config", "--images"], dry_run=dry_run)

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
        print(json.dumps({"backup": result}, ensure_ascii=False), flush=True)
    else:
        result = {"destination": str(destination), "dry_run": True}

    _run(
        ["docker", "compose", "-f", str(compose), "up", "-d", "--no-deps", service],
        dry_run=dry_run,
    )
    return {"image": image, "service": service, "backup": result, "dry_run": dry_run}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--compose", type=Path, required=True)
    parser.add_argument("--db", type=Path, required=True)
    parser.add_argument("--backup-dir", type=Path, required=True)
    parser.add_argument("--image", required=True)
    parser.add_argument("--service", default="tg-copy")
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
            dry_run=args.dry_run,
        )
    except Exception as exc:
        print(f"deploy failed: {exc}", file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
