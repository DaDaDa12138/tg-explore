#!/usr/bin/env python3
"""Create a consistent SQLite backup with the online backup API.

A plain ``cp tgcopy.db`` can miss the WAL and produce an older revision. The
backup API checkpoints a consistent snapshot while the application keeps
running, then verifies it before reporting success.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import sqlite3
import sys
from pathlib import Path


def _count(conn: sqlite3.Connection, table: str) -> int:
    exists = conn.execute(
        "select 1 from sqlite_master where type='table' and name=?", (table,)
    ).fetchone()
    if not exists:
        return 0
    return int(conn.execute(f"select count(*) from {table}").fetchone()[0])


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def backup(source: Path, destination: Path) -> dict[str, object]:
    if not source.is_file():
        raise FileNotFoundError(source)
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination.with_name(f".{destination.name}.{os.getpid()}.tmp")
    if temporary.exists():
        temporary.unlink()
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(temporary)
        try:
            src.backup(dst)
            integrity = dst.execute("pragma integrity_check").fetchone()[0]
            revision = dst.execute("select version_num from alembic_version").fetchone()[0]
            files = _count(dst, "library_files")
            parts = _count(dst, "library_parts")
            jobs = _count(dst, "library_jobs")
            cleanups = _count(dst, "library_cleanups")
        finally:
            dst.close()
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    finally:
        src.close()
    if integrity != "ok":
        temporary.unlink(missing_ok=True)
        raise RuntimeError(f"backup integrity_check={integrity}")
    try:
        os.chmod(temporary, 0o600)
        with temporary.open("rb") as handle:
            os.fsync(handle.fileno())
        os.replace(temporary, destination)
        dir_fd = os.open(destination.parent, os.O_RDONLY)
        try:
            os.fsync(dir_fd)
        finally:
            os.close(dir_fd)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise
    return {
        "source": str(source),
        "destination": str(destination),
        "bytes": destination.stat().st_size,
        "sha256": _sha256(destination),
        "integrity": integrity,
        "revision": revision,
        "files": files,
        "parts": parts,
        "jobs": jobs,
        "cleanups": cleanups,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--destination", type=Path, required=True)
    args = parser.parse_args(argv)
    try:
        print(json.dumps(backup(args.source, args.destination), ensure_ascii=False))
    except Exception as exc:
        print(f"backup failed: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
