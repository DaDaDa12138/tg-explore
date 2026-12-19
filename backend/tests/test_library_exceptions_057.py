"""057: file-grouped archive exceptions, version evidence and persisted review."""
from __future__ import annotations

import json

from app.db.models import (
    LIB_FILE_DONE,
    Account,
    Library,
    LibraryArchiveReviewEvent,
    LibraryFile,
    LibraryFileCheck,
    LibraryFileVersion,
    LibraryJob,
    LibraryManifestGeneration,
)


def _seed(client, *, create_other: bool = False):
    async def seed():
        async with client.app.state.db.write() as session:
            account = Account(phone="+10005700", status="online")
            session.add(account)
            await session.flush()
            library = Library(
                name="异常分组库", account_id=account.id, channel_id=777057,
                root="/srv/secret-root", verify_mode="sample",
            )
            session.add(library)
            await session.flush()
            active = LibraryJob(
                library_id=library.id, kind="upload", status="running",
                total=2, done=0, manifest_state="none", manifest_generation=0,
            )
            failed = LibraryJob(
                library_id=library.id, kind="upload", status="done",
                total=1, done=1, manifest_state="sent", manifest_generation=1,
                manifest_message_id=9101, manifest_size=99,
            )
            session.add_all([active, failed])
            await session.flush()
            row_a = LibraryFile(
                library_id=library.id, job_id=failed.id, rel_path="Movies/Season 1/异常.mkv",
                name="异常.mkv", media_kind="video", size=30, mtime_ns=1,
                sha256="a" * 64, hash_provenance="original_local_bound",
                version_uuid="v1", status=LIB_FILE_DONE, part_count=1,
                cleanup_state="retained", cleanup_reason="",
            )
            row_b = LibraryFile(
                library_id=library.id, job_id=active.id, rel_path="Shows/另一剧/第二集.mkv",
                name="第二集.mkv", media_kind="video", size=40, mtime_ns=1,
                sha256="c" * 64, hash_provenance="original_local_bound",
                status="uploading",
            )
            session.add_all([row_a, row_b])
            await session.flush()
            session.add_all([
                LibraryFileVersion(
                    file_id=row_a.id, version_uuid="v1", job_id=failed.id,
                    size=30, sha256="a" * 64, hash_provenance="original_local_bound",
                    state="current", published_at=row_a.created_at,
                ),
                LibraryFileVersion(
                    file_id=row_a.id, version_uuid="v2", job_id=active.id,
                    size=30, sha256="a" * 64, hash_provenance="original_local_bound",
                    state="verified",
                ),
                LibraryFileVersion(
                    file_id=row_a.id, version_uuid="v3", job_id=failed.id,
                    size=30, sha256="b" * 64, hash_provenance="original_local_bound",
                    state="failed",
                ),
                LibraryFileVersion(
                    file_id=row_b.id, version_uuid="v4", job_id=active.id,
                    size=40, sha256="c" * 64, hash_provenance="original_local_bound",
                    state="verified",
                ),
                LibraryManifestGeneration(
                    job_id=active.id, generation=0, state="none",
                ),
                LibraryManifestGeneration(
                    job_id=failed.id, generation=1, state="sent", message_id=9101,
                    document_id=9102, document_dc_id=2, document_size=99, size=99,
                    sha256="d" * 64,
                ),
                LibraryFileCheck(
                    file_id=row_a.id, library_id=library.id, job_id=failed.id,
                    version_uuid="v3", mode="sample", result="failed",
                    error_message="remote hash mismatch at /srv/secret-root/remote",
                ),
            ])
            other_id = None
            if create_other:
                other = Library(
                    name="另一库", account_id=account.id, channel_id=777058,
                    root="/srv/other-root", verify_mode="sample",
                )
                session.add(other)
                await session.flush()
                other_id = other.id
            return library.id, row_a.id, row_b.id, active.id, failed.id, other_id

    return client.portal.call(seed)


def test_file_groups_candidate_compare_and_review_lifecycle(client, admin):
    library_id, file_a, file_b, active_job, failed_job, other_library = _seed(client, create_other=True)
    headers = {"x-csrf-token": admin}

    default = client.get(f"/api/library/libraries/{library_id}/exceptions").json()
    assert default["view"] == "files"
    assert default["summary"]["needs_review_files"] == 1
    assert default["summary"]["needs_review_versions"] == 1
    assert default["summary"]["active_files"] == 2
    assert default["pagination"]["total"] == 1
    group = default["items"][0]
    assert group["file_id"] == file_a
    assert group["candidate_count"] == 1
    assert group["candidate_total"] == 2
    assert group["primary_kind"] == "failed_candidate"
    assert [item["candidate_version_uuid"] for item in group["items"]] == ["v3"]
    assert group["review_progress"] == "0/2"
    assert "secret-root" not in json.dumps(default, ensure_ascii=False)

    all_groups = client.get(
        f"/api/library/libraries/{library_id}/exceptions",
        params={"group": "files", "scope": "all"},
    ).json()
    assert all_groups["pagination"]["total"] == 2
    by_file = {g["file_id"]: g for g in all_groups["items"]}
    assert by_file[file_a]["candidate_total"] == 2
    assert {i["kind"] for i in by_file[file_a]["items"]} == {"verified_unpublished", "failed_candidate"}
    assert by_file[file_b]["candidate_total"] == 1

    by_job = client.get(
        f"/api/library/libraries/{library_id}/exceptions",
        params={"group": "files", "scope": "all", "job_id": failed_job},
    ).json()
    assert by_job["pagination"]["total"] == 1
    assert by_job["pagination"]["matched_candidates"] == 1
    assert by_job["items"][0]["file_id"] == file_a
    assert by_job["items"][0]["candidate_count"] == 1
    assert by_job["items"][0]["candidate_total"] == 2

    failed_only = client.get(
        f"/api/library/libraries/{library_id}/exceptions",
        params={"scope": "all", "candidate_state": "failed"},
    ).json()
    assert failed_only["pagination"]["total"] == 1
    assert {i["kind"] for i in failed_only["items"][0]["items"]} == {"failed_candidate"}

    search = client.get(
        f"/api/library/libraries/{library_id}/exceptions",
        params={"scope": "all", "q": "第二集"},
    ).json()
    assert [g["file_id"] for g in search["items"]] == [file_b]

    detail = client.get(
        f"/api/library/libraries/{library_id}/exceptions/{file_a}",
        params={"version_uuid": "v2"},
    ).json()
    assert detail["current"]["version_uuid"] == "v1"
    assert detail["candidate"]["version_uuid"] == "v2"
    assert detail["compare"]["result"] == "identical_digest"
    assert detail["compare"]["verified_remote"] is False
    assert detail["manifest"]["ledger"] is None
    assert detail["candidate"]["manifest"]["manifest_evidence"] == "not_sent"
    assert {c["version_uuid"] for c in detail["candidates"]} == {"v2", "v3"}
    assert len(detail["checks"]) == 0  # another version's failed check is not reused

    failed_detail = client.get(
        f"/api/library/libraries/{library_id}/exceptions/{file_a}",
        params={"version_uuid": "v3"},
    ).json()
    assert failed_detail["compare"]["result"] == "different"
    assert failed_detail["candidate"]["manifest"]["manifest_evidence"] == "sent_unknown_payload"
    assert failed_detail["manifest"]["ledger"]["generation"] == 1
    assert len(failed_detail["checks"]) == 1
    assert failed_detail["checks"][0]["version_uuid"] == "v3"
    assert "secret-root" not in json.dumps(failed_detail, ensure_ascii=False)
    fingerprint = failed_detail["evidence_fingerprint"]

    # Cross-library read and write are isolated.
    assert other_library is not None and other_library != library_id
    assert client.get(f"/api/library/libraries/{other_library}/exceptions/{file_a}").status_code == 404
    assert client.post(
        f"/api/library/libraries/{other_library}/exceptions/{file_a}/reviews",
        headers=headers,
        json={"kind": "failed_candidate", "version_uuid": "v3", "action": "review", "status": "seen", "note": "", "expected_fingerprint": fingerprint},
    ).status_code == 404

    url = f"/api/library/libraries/{library_id}/exceptions/{file_a}/reviews"
    seen = client.post(url, headers=headers, json={
        "kind": "failed_candidate", "version_uuid": "v3", "action": "review",
        "status": "seen", "note": "先记录，等待确认", "expected_fingerprint": fingerprint,
        "expected_revision": 0,
    })
    assert seen.status_code == 200, seen.text
    first = seen.json()
    assert first["changed"] is True
    assert first["review"]["status"] == "seen"
    assert first["review"]["revision"] == 1
    # seen is not reviewed: the item stays in the open alert scope.
    assert client.get(f"/api/library/libraries/{library_id}/exceptions").json()["items"][0]["file_id"] == file_a

    reviewed = client.post(url, headers=headers, json={
        "kind": "failed_candidate", "version_uuid": "v3", "action": "review",
        "status": "reviewed", "note": "已看；保留当前索引", "expected_fingerprint": fingerprint,
        "expected_revision": 1,
    })
    assert reviewed.status_code == 200, reviewed.text
    assert reviewed.json()["review"]["revision"] == 2

    # A human review must not hide active workflow alerts.
    assert client.get(f"/api/library/libraries/{library_id}/exceptions").json()["pagination"]["total"] == 0
    reviewed_scope = client.get(
        f"/api/library/libraries/{library_id}/exceptions", params={"scope": "reviewed"},
    ).json()
    assert reviewed_scope["summary"]["reviewed_versions"] == 1
    assert reviewed_scope["items"][0]["file_id"] == file_a
    active_scope = client.get(
        f"/api/library/libraries/{library_id}/exceptions", params={"scope": "active"},
    ).json()
    assert {g["file_id"] for g in active_scope["items"]} == {file_a, file_b}

    # Changing the candidate fact makes the conclusion stale; the old note and
    # event survive and the item returns to the open scope.
    async def change_candidate():
        async with client.app.state.db.write() as session:
            version = await session.get(LibraryFileVersion, 3)
            assert version is not None and version.version_uuid == "v3"
            version.size = 31

    client.portal.call(change_candidate)
    stale = client.get(
        f"/api/library/libraries/{library_id}/exceptions", params={"review": "stale"},
    ).json()
    assert stale["pagination"]["total"] == 1
    assert stale["items"][0]["items"][0]["review"]["stale"] is True
    assert stale["items"][0]["items"][0]["review"]["note"] == "已看；保留当前索引"
    assert stale["items"][0]["needs_review"] is True

    stale_detail = client.get(
        f"/api/library/libraries/{library_id}/exceptions/{file_a}", params={"version_uuid": "v3"},
    ).json()
    new_fingerprint = stale_detail["evidence_fingerprint"]
    assert new_fingerprint != fingerprint
    old = client.post(url, headers=headers, json={
        "kind": "failed_candidate", "version_uuid": "v3", "action": "review",
        "status": "conflict", "note": "x", "expected_fingerprint": fingerprint,
        "expected_revision": 2,
    })
    assert old.status_code == 409
    assert old.json()["detail"]["code"] == "EVIDENCE_CHANGED"

    conflict = client.post(url, headers=headers, json={
        "kind": "failed_candidate", "version_uuid": "v3", "action": "review",
        "status": "conflict", "note": "证据冲突，继续待核查", "expected_fingerprint": new_fingerprint,
        "expected_revision": 2,
    })
    assert conflict.status_code == 200, conflict.text
    assert conflict.json()["review"]["revision"] == 3

    reopened = client.post(url, headers=headers, json={
        "kind": "failed_candidate", "version_uuid": "v3", "action": "reopen",
        "status": "seen", "note": "", "expected_fingerprint": new_fingerprint,
        "expected_revision": 3,
    })
    assert reopened.status_code == 200, reopened.text
    assert reopened.json()["review"]["status"] == "reopened"
    assert reopened.json()["review"]["note"] == "证据冲突，继续待核查"
    again = client.post(url, headers=headers, json={
        "kind": "failed_candidate", "version_uuid": "v3", "action": "reopen",
        "status": "seen", "note": "", "expected_fingerprint": new_fingerprint,
        "expected_revision": 4,
    })
    assert again.status_code == 200
    assert again.json()["changed"] is False

    async def counts():
        from sqlalchemy import func, select

        async with client.app.state.db.read() as session:
            reviews = (await session.execute(select(func.count()).select_from(__import__("app.db.models", fromlist=["LibraryArchiveReview"]).LibraryArchiveReview))).scalar()
            events = (await session.execute(select(func.count()).select_from(LibraryArchiveReviewEvent))).scalar()
            return reviews, events

    reviews, events = client.portal.call(counts)
    assert reviews == 1
    assert events >= 4  # create, change, change, reopen (repeat is idempotent)

    bad_version = client.post(url, headers=headers, json={
        "kind": "failed_candidate", "version_uuid": "no-such-version", "action": "review",
        "status": "seen", "note": "", "expected_fingerprint": new_fingerprint,
    })
    assert bad_version.status_code == 404

    # Export sanitizes spreadsheet formulas and still refuses unbounded dumps.
    async def formula_name():
        async with client.app.state.db.write() as session:
            row = await session.get(LibraryFile, file_a)
            assert row is not None
            row.rel_path = "=cmd|' /C calc'!A0, 带逗号"
            row.name = "@SUM(1,2)"

    client.portal.call(formula_name)
    csv_response = client.get(
        f"/api/library/libraries/{library_id}/exceptions/export",
        params={"format": "csv", "scope": "all", "limit": 5000},
    )
    assert csv_response.status_code == 200
    assert "X-Export-Rows" in csv_response.headers
    assert "'=cmd|" in csv_response.text
    assert "\r\n=cmd|" not in csv_response.text
    json_response = client.get(
        f"/api/library/libraries/{library_id}/exceptions/export",
        params={"format": "json", "scope": "all"},
    )
    exported = json.loads(json_response.text)
    assert exported["items"][0]["rel_path"] == "=cmd|' /C calc'!A0, 带逗号"
    assert client.get(
        f"/api/library/libraries/{library_id}/exceptions/export",
        params={"format": "csv", "limit": 10001},
    ).status_code == 422
    assert client.get(
        f"/api/library/libraries/{library_id}/exceptions/export",
        params={"format": "csv", "scope": "all", "limit": 1},
    ).status_code == 422

    client.cookies.clear()
    assert client.get(f"/api/library/libraries/{library_id}/exceptions").status_code == 401
