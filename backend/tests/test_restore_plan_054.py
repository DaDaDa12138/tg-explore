"""054: restore dry-run never merges tombstones, duplicates or missing parts."""

from __future__ import annotations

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
        ExistingFile("same.bin", size=10, sha256="a" * 64, version_uuid="v3"),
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
