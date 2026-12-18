#!/usr/bin/env python3
"""Read-only restore dry-run: compare a manifest with library_files.

Never writes to the database and never deletes remote or local data.
"""

from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "backend") not in sys.path:
    sys.path.insert(0, str(ROOT / "backend"))

from app.library import importer


def load_existing(db_path: Path, library_id: int) -> list[importer.ExistingFile]:
    uri = f"file:{db_path.resolve()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            "select id, rel_path, size, sha256, status, deleted_at, version_uuid, hash_provenance "
            "from library_files where library_id = ? order by id",
            (int(library_id),),
        ).fetchall()
        versions: dict[int, list[str]] = {}
        try:
            for version in connection.execute(
                "select v.file_id, v.version_uuid from library_file_versions v "
                "join library_files f on f.id = v.file_id where f.library_id = ?",
                (int(library_id),),
            ):
                versions.setdefault(int(version[0]), []).append(str(version[1] or ""))
        except sqlite3.OperationalError:
            versions = {}
        parts_by_file: dict[int, dict[str, list[tuple[int, ...]]]] = {}
        try:
            for part in connection.execute(
                "select p.file_id, p.version_uuid, p.idx, p.offset, p.length, "
                "p.message_id, p.channel_id, p.document_id, p.document_dc_id, "
                "p.document_size, p.remote_account_id from library_parts p "
                "join library_files f on f.id = p.file_id where f.library_id = ?",
                (int(library_id),),
            ):
                parts_by_file.setdefault(int(part[0]), {}).setdefault(
                    str(part[1] or ""), []
                ).append(
                    (
                        int(part[2] or 0),
                        int(part[3] or 0),
                        int(part[4] or 0),
                        int(part[5] or 0),
                        int(part[6] or 0),
                        int(part[7] or 0),
                        int(part[8] or 0),
                        int(part[9] or 0),
                        int(part[10] or 0),
                    )
                )
        except sqlite3.OperationalError:
            parts_by_file = {}
    finally:
        connection.close()

    def part_map(file_id: int, version_uuid: str) -> tuple[tuple[int, ...], ...]:
        by_version = parts_by_file.get(file_id, {})
        selected = by_version.get(version_uuid)
        if selected is None and version_uuid:
            selected = by_version.get("")
        return tuple(sorted(selected or ()))

    return [
        importer.ExistingFile(
            rel_path=str(row["rel_path"] or ""),
            size=int(row["size"] or 0),
            sha256=str(row["sha256"] or ""),
            status=str(row["status"] or ""),
            deleted_at=row["deleted_at"],
            version_uuid=str(row["version_uuid"] or ""),
            hash_provenance=str(row["hash_provenance"] or ""),
            versions=tuple(versions.get(int(row["id"]), [])),
            part_map=part_map(int(row["id"]), str(row["version_uuid"] or "")),
        )
        for row in rows
    ]


def load_scope(db_path: Path, library_id: int) -> dict:
    """Read the library identity used to validate a manifest's declared scope."""
    uri = f"file:{db_path.resolve()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    try:
        row = connection.execute(
            "select id, account_id, channel_id from libraries where id = ?",
            (int(library_id),),
        ).fetchone()
        if row is None:
            return {}
        return {
            "library_id": int(row["id"] or 0),
            "account_id": int(row["account_id"] or 0),
            "channel_id": int(row["channel_id"] or 0),
        }
    except sqlite3.OperationalError:
        return {}
    finally:
        connection.close()


def load_sent_ledger(db_path: Path, library_id: int) -> list[dict]:
    """Read sent manifest receipts; never returns payload bodies."""
    uri = f"file:{db_path.resolve()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    connection.row_factory = sqlite3.Row
    try:
        rows = connection.execute(
            "select g.generation, g.uuid, g.sha256, g.size, g.message_id, "
            "g.document_id, g.peer_id, g.document_dc_id, g.document_size "
            "from library_manifest_generations g "
            "join library_jobs j on j.id = g.job_id "
            "where j.library_id = ? and g.state = 'sent' order by g.generation, g.id",
            (int(library_id),),
        ).fetchall()
    except sqlite3.OperationalError:
        return []
    finally:
        connection.close()
    return [
        {
            "generation": int(row["generation"] or 0),
            "uuid": str(row["uuid"] or ""),
            "sha256": str(row["sha256"] or ""),
            "size": int(row["size"] or 0),
            "message_id": int(row["message_id"] or 0),
            "document_id": int(row["document_id"] or 0),
            "peer_id": int(row["peer_id"] or 0),
            "document_dc_id": int(row["document_dc_id"] or 0),
            "document_size": int(row["document_size"] or 0),
        }
        for row in rows
    ]


def build_plan(manifest_path: Path, *, db_path: Path | None, library_id: int) -> dict:
    parsed = importer.parse_manifest(manifest_path.read_bytes())
    existing = load_existing(db_path, library_id) if db_path is not None else []
    errors = list(parsed.errors)
    if parsed.library_id and library_id and parsed.library_id != library_id:
        errors.append(
            f"manifest library_id {parsed.library_id} does not match --library-id {library_id}"
        )
    if db_path is not None:
        scope = load_scope(db_path, library_id)
        if parsed.library_id and scope.get("library_id") and parsed.library_id != scope["library_id"]:
            errors.append("manifest library_id does not match the database library")
        if parsed.account_id and scope.get("account_id") and parsed.account_id != scope["account_id"]:
            errors.append("manifest account_id does not match the database library")
        if parsed.channel_id and scope.get("channel_id") and parsed.channel_id != scope["channel_id"]:
            errors.append("manifest channel_id does not match the database library")
    return {
        "manifest_errors": errors,
        "manifest": {
            "manifest_uuid": parsed.manifest_uuid,
            "generation": parsed.generation,
            "library_id": parsed.library_id,
            "account_id": parsed.account_id,
            "channel_id": parsed.channel_id,
            "source_hash": parsed.source_hash,
            "tombstones": list(parsed.tombstones),
        },
        "manifest_ledger": load_sent_ledger(db_path, library_id) if db_path is not None else [],
        "plan": importer.plan_restore(
            parsed.files,
            existing,
            duplicate_paths=parsed.duplicate_paths,
            tombstones=parsed.tombstones,
        ).as_dict(),
    }


def exit_status(result: dict) -> tuple[int, str]:
    """Stable exit states: parse errors, conflicts, unknown, missing, clean."""
    if result["manifest_errors"]:
        return 2, "manifest_errors"
    plan = result["plan"]
    if plan.get("conflicts"):
        return 3, "conflicts"
    if plan.get("unknown"):
        return 4, "unknown"
    if plan.get("missing"):
        return 5, "missing"
    return 0, "clean"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path, help="manifest JSON file")
    parser.add_argument("--db", type=Path, help="SQLite database (read-only)")
    parser.add_argument("--library-id", type=int, default=0, help="library id for --db")
    args = parser.parse_args(argv)
    if args.db is not None and args.library_id <= 0:
        parser.error("--library-id is required with --db")
    result = build_plan(
        args.manifest,
        db_path=args.db,
        library_id=args.library_id,
    )
    code, state = exit_status(result)
    result["exit"] = {"code": code, "state": state}
    print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
    return code


if __name__ == "__main__":
    raise SystemExit(main())
