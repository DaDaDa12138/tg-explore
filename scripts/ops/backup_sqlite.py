#!/usr/bin/env python3
"""Create a consistent SQLite backup with the online backup API.

A plain ``cp tgcopy.db`` can miss the WAL and produce an older revision. The
backup API checkpoints a consistent snapshot while the application keeps
running, then verifies it before reporting success.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from pathlib import Path


def backup(source: Path, destination: Path) -> dict[str, object]:
    if not source.is_file():
        raise FileNotFoundError(source)
    if destination.exists():
        raise FileExistsError(destination)
    destination.parent.mkdir(parents=True, exist_ok=True)
    src = sqlite3.connect(f"file:{source}?mode=ro", uri=True)
    try:
        dst = sqlite3.connect(destination)
        try:
            src.backup(dst)
            integrity = dst.execute("pragma integrity_check").fetchone()[0]
            revision = dst.execute("select version_num from alembic_version").fetchone()[0]
            files = dst.execute("select count(*) from library_files").fetchone()[0]
        finally:
            dst.close()
    finally:
        src.close()
    os.chmod(destination, 0o600)
    if integrity != "ok":
        raise RuntimeError(f"backup integrity_check={integrity}")
    return {
        "source": str(source),
        "destination": str(destination),
        "bytes": destination.stat().st_size,
        "integrity": integrity,
        "revision": revision,
        "files": files,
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
