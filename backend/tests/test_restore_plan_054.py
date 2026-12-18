"""054: restore dry-run never merges tombstones, duplicates or missing parts."""

from __future__ import annotations

from pathlib import Path

from app.library.importer import ExistingFile, ImportFile, ImportPart, plan_restore


def _file(path: str, *, document_id: int | None = 10, message_id: int = 100, size: int = 10):
    return ImportFile(
        path,
        size,
        "a" * 64,
        "application/octet-stream",
        (
            ImportPart(
                0,
                0,
                size,
                message_id,
                channel_id=777001,
                document_id=document_id,
                document_size=size if document_id else None,
                remote_account_id=1 if document_id else None,
            ),
        ),
    )


def test_restore_plan_reports_added_conflicts_tombstones_and_unknown():
    files = [
        _file("new.bin"),
        _file("changed.bin"),
        _file("deleted.bin"),
        _file("legacy.bin", document_id=None),
        _file("missing.bin", message_id=0),
        _file("same.bin"),
    ]
    existing = [
        ExistingFile("changed.bin", size=11, sha256="b" * 64, version_uuid="v1"),
        ExistingFile("deleted.bin", deleted_at=object(), version_uuid="v2"),
        ExistingFile(
            "same.bin",
            size=10,
            sha256="a" * 64,
            version_uuid="v3",
            part_map=((0, 0, 10, 100, 777001, 10, 0, 10, 1),),
        ),
        ExistingFile("old-tombstone.bin", deleted_at=object(), version_uuid="v4"),
    ]
    plan = plan_restore(files, existing).as_dict()
    assert plan["added"] == ["new.bin"]
    assert plan["conflicts"] == ["changed.bin"]
    assert plan["deleted_markers"] == ["deleted.bin", "old-tombstone.bin"]
    assert plan["unknown"] == ["legacy.bin"]
    assert plan["missing"] == ["missing.bin"]
    assert plan["unchanged"] == ["same.bin"]


def test_restore_plan_treats_duplicate_paths_and_multiple_versions_as_conflicts():
    files = [_file("same.bin"), _file("same.bin")]
    existing = [
        ExistingFile("multi.bin", size=10, sha256="a" * 64, version_uuid="v1"),
        ExistingFile("multi.bin", size=10, sha256="a" * 64, version_uuid="v2"),
    ]
    plan = plan_restore(files + [_file("multi.bin")], existing).as_dict()
    assert plan["conflicts"] == ["multi.bin", "same.bin"]
    assert plan["added"] == []


def _manifest_entry(path: str, *, size: int = 10, sha: str = "a" * 64, document_id: int = 10):
    part = {
        "idx": 0,
        "offset": 0,
        "length": size,
        "message_id": 100,
        "channel_id": 777001,
    }
    if document_id:
        part.update(
            document_id=document_id,
            document_size=size,
            remote_account_id=1,
        )
    return {"rel_path": path, "size": size, "sha256": sha, "parts": [part]}


def test_restore_dry_run_cli_reads_db_read_only(tmp_path):
    import json
    import sqlite3
    import subprocess
    import sys

    db_path = tmp_path / "library.db"
    connection = sqlite3.connect(db_path)
    connection.execute(
        "create table library_files ("
        "id integer primary key, library_id integer, rel_path text, size integer, "
        "sha256 text, status text, deleted_at text, version_uuid text, hash_provenance text)"
    )
    rows = [
        (1, 4, "changed.bin", 11, "b" * 64, "done", None, "v1", "legacy_unknown"),
        (2, 4, "deleted.bin", 10, "a" * 64, "done", "2026-01-01", "v2", "legacy_unknown"),
        (3, 4, "same.bin", 10, "a" * 64, "done", None, "v3", "original_local_bound"),
        (4, 4, "old-tombstone.bin", 10, "a" * 64, "done", "2026-01-02", "v4", "legacy_unknown"),
    ]
    connection.executemany(
        "insert into library_files values (?,?,?,?,?,?,?,?,?)", rows
    )
    connection.execute(
        "create table library_parts ("
        "file_id integer, version_uuid text, idx integer, offset integer, length integer, "
        "message_id integer, channel_id integer, document_id integer, document_dc_id integer, "
        "document_size integer, remote_account_id integer)"
    )
    connection.execute(
        "insert into library_parts values (3, 'v3', 0, 0, 10, 100, 777001, 10, 0, 10, 1)"
    )
    connection.commit()
    connection.close()

    manifest = {
        "format": "tgcopy-library-manifest/1",
        "files": [
            _manifest_entry("new.bin"),
            _manifest_entry("changed.bin"),
            _manifest_entry("deleted.bin"),
            _manifest_entry("legacy.bin", document_id=0),
            _manifest_entry("same.bin"),
        ],
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))

    script = Path(__file__).resolve().parents[2] / "scripts/ops/restore_plan.py"
    result = subprocess.run(
        [
            sys.executable,
            str(script),
            "--manifest",
            str(manifest_path),
            "--db",
            str(db_path),
            "--library-id",
            "4",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 3, result.stderr
    output = json.loads(result.stdout)
    assert output["exit"] == {"code": 3, "state": "conflicts"}
    assert output["manifest_errors"] == []
    assert output["plan"]["added"] == ["new.bin"]
    assert output["plan"]["conflicts"] == ["changed.bin"]
    assert output["plan"]["deleted_markers"] == ["deleted.bin", "old-tombstone.bin"]
    assert output["plan"]["unknown"] == ["legacy.bin"]
    assert output["plan"]["unchanged"] == ["same.bin"]

    connection = sqlite3.connect(db_path)
    assert connection.execute("select count(*) from library_files").fetchone()[0] == 4
    connection.close()


def test_restore_dry_run_cli_reports_manifest_errors(tmp_path):
    import json
    import subprocess
    import sys

    manifest = {
        "format": "tgcopy-library-manifest/1",
        "files": [_manifest_entry("same.bin"), _manifest_entry("same.bin")],
    }
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(json.dumps(manifest))
    script = Path(__file__).resolve().parents[2] / "scripts/ops/restore_plan.py"
    result = subprocess.run(
        [sys.executable, str(script), "--manifest", str(manifest_path)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 2
    output = json.loads(result.stdout)
    assert any("duplicate path" in item for item in output["manifest_errors"])


def test_restore_plan_conflicts_on_a_different_part_map_with_same_size_and_hash():
    file = _file("same.bin")
    existing = [
        ExistingFile(
            "same.bin",
            size=10,
            sha256="a" * 64,
            version_uuid="v3",
            part_map=((0, 0, 10, 101, 777001, 10, 0, 10, 1),),
        )
    ]
    plan = plan_restore([file], existing).as_dict()
    assert plan["conflicts"] == ["same.bin"]
    assert plan["unchanged"] == []
