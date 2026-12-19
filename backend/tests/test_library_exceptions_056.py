"""056: archive exception workbench is read-only and version/job scoped."""
from __future__ import annotations

import json

from app.db.models import (
    LIB_FILE_DONE,
    Account,
    Library,
    LibraryFile,
    LibraryFileCheck,
    LibraryFileVersion,
    LibraryJob,
    LibraryManifestEvent,
    LibraryManifestGeneration,
    LibraryQuarantineIntent,
    LibrarySourceCleanup,
)


def _seed(client):
    async def seed():
        async with client.app.state.db.write() as session:
            account = Account(phone="+10005600", status="online")
            session.add(account)
            await session.flush()
            library = Library(
                name="异常工作台库",
                account_id=account.id,
                channel_id=777056,
                root="/srv/media",
                verify_mode="sample",
            )
            session.add(library)
            await session.flush()
            active_job = LibraryJob(
                library_id=library.id,
                kind="upload",
                status="running",
                total=1,
                done=0,
                manifest_state="none",
                manifest_generation=0,
            )
            session.add(active_job)
            failed_job = LibraryJob(
                library_id=library.id,
                kind="upload",
                status="done",
                total=1,
                done=1,
                manifest_state="sent",
                manifest_generation=1,
                manifest_message_id=9001,
                manifest_size=12,
            )
            session.add(failed_job)
            await session.flush()
            row = LibraryFile(
                library_id=library.id,
                job_id=failed_job.id,
                rel_path="Movies/异常 文件.mkv",
                name="异常 文件.mkv",
                media_kind="video",
                size=12,
                mtime_ns=1,
                sha256="a" * 64,
                hash_provenance="original_local_bound",
                version_uuid="v1",
                status=LIB_FILE_DONE,
                part_count=1,
                parts_json=[{"idx": 0, "offset": 0, "length": 12, "message_id": 1}],
                cleanup_state="quarantine_conflict",
                cleanup_reason="original path is occupied; quarantine preserved at /data/secret/quarantine.mkv",
                cleanup_error="original path is occupied; quarantine preserved at /data/secret/quarantine.mkv",
            )
            session.add(row)
            await session.flush()
            session.add_all(
                [
                    LibraryFileVersion(
                        file_id=row.id,
                        version_uuid="v1",
                        job_id=failed_job.id,
                        size=12,
                        sha256="a" * 64,
                        hash_provenance="original_local_bound",
                        state="current",
                    ),
                    LibraryFileVersion(
                        file_id=row.id,
                        version_uuid="v2",
                        job_id=active_job.id,
                        size=12,
                        sha256="a" * 64,
                        hash_provenance="original_local_bound",
                        state="verified",
                    ),
                    LibraryFileVersion(
                        file_id=row.id,
                        version_uuid="v3",
                        job_id=failed_job.id,
                        size=12,
                        sha256="b" * 64,
                        hash_provenance="original_local_bound",
                        state="failed",
                    ),
                    LibraryManifestGeneration(
                        job_id=active_job.id,
                        generation=0,
                        state="none",
                    ),
                    LibraryManifestGeneration(
                        job_id=failed_job.id,
                        generation=1,
                        uuid="m1",
                        state="sent",
                        message_id=9001,
                        document_id=9002,
                        document_dc_id=2,
                        document_size=12,
                        size=12,
                        sha256="c" * 64,
                    ),
                    LibraryManifestEvent(
                        job_id=failed_job.id,
                        generation=1,
                        state="sent",
                        uuid="m1",
                        message_id=9001,
                        document_id=9002,
                    ),
                    LibraryFileCheck(
                        file_id=row.id,
                        library_id=library.id,
                        job_id=failed_job.id,
                        version_uuid="v3",
                        mode="sample",
                        result="failed",
                        error_message="remote hash mismatch at /data/secret/remote",
                    ),
                    LibrarySourceCleanup(
                        file_id=row.id,
                        library_id=library.id,
                        job_id=failed_job.id,
                        version_uuid="v1",
                        state="quarantine_conflict",
                        reason="original path is occupied; quarantine preserved at /data/secret/quarantine.mkv",
                    ),
                    LibraryQuarantineIntent(
                        attempt_id="attempt-056",
                        library_id=library.id,
                        file_id=row.id,
                        version_uuid="v1",
                        job_id=failed_job.id,
                        state="quarantine_conflict",
                        outcome="path_occupied",
                        detail="original path is occupied; quarantine preserved at /data/secret/quarantine.mkv",
                        source_path="/srv/media/Movies/异常 文件.mkv",
                        quarantine_path="/srv/media/Movies/.tgcopy-cleanup-attempt-056.异常 文件.mkv",
                        source_size=12,
                        source_mtime_ns=1,
                        source_ino=3,
                        source_dev=4,
                        source_ctime_ns=5,
                    ),
                ]
            )
            return library.id, row.id, active_job.id, failed_job.id

    return client.portal.call(seed)


def test_exception_workbench_lists_filters_and_details(client, admin):
    library_id, file_id, active_job, failed_job = _seed(client)
    response = client.get(f"/api/library/libraries/{library_id}/exceptions", params={"group": "versions", "scope": "all"})
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["summary"]["total"] == 3
    assert body["summary"]["by_kind"] == {
        "verified_unpublished": 1,
        "failed_candidate": 1,
        "cleanup_issue": 1,
        "historical_unknown": 0,
    }
    assert {item["kind"] for item in body["items"]} == {
        "verified_unpublished",
        "failed_candidate",
        "cleanup_issue",
    }
    assert all(item["file_id"] == file_id for item in body["items"])
    # No absolute host paths in the browser payload.
    assert "/data/secret" not in response.text
    assert "/srv/media" not in response.text

    verified = client.get(
        f"/api/library/libraries/{library_id}/exceptions",
        params={"group": "versions", "kind": "verified_unpublished", "scope": "active", "job_id": active_job},
    ).json()
    assert verified["pagination"]["total"] == 1
    assert verified["items"][0]["candidate_version_uuid"] == "v2"
    assert verified["items"][0]["reason_code"] == "verified_manifest_pending"
    assert verified["items"][0]["active"] is True

    failed = client.get(
        f"/api/library/libraries/{library_id}/exceptions",
        params={"group": "versions", "kind": "failed_candidate", "q": "异常 文件"},
    ).json()
    assert failed["pagination"]["total"] == 1
    assert failed["items"][0]["reason_code"] == "failed_candidate_old_current"
    assert failed["items"][0]["current_exists"] is True

    history = client.get(
        f"/api/library/libraries/{library_id}/exceptions",
        params={"group": "versions", "scope": "open", "kind": "failed_candidate", "job_id": failed_job},
    ).json()
    assert history["pagination"]["total"] == 1

    detail = client.get(
        f"/api/library/libraries/{library_id}/exceptions/{file_id}",
        params={"version_uuid": "v2"},
    )
    assert detail.status_code == 200, detail.text
    data = detail.json()
    assert data["current"]["version_uuid"] == "v1"
    assert data["current"]["exists"] is True
    assert data["candidate"]["version_uuid"] == "v2"
    assert data["job"]["id"] == active_job
    assert data["plan"]["reason_code"] == "verified_manifest_pending"
    assert data["plan"]["forbidden_actions"]
    assert data["manifest"]["ledger"] is None
    assert data["candidate"]["manifest"]["manifest_evidence"] == "not_sent"
    assert data["checks"] == []
    assert data["quarantine"][0]["attempt_id"] == "attempt-056"
    assert "/data/secret" not in detail.text
    assert "/srv/media" not in detail.text

    csv_response = client.get(
        f"/api/library/libraries/{library_id}/exceptions/export",
        params={"format": "csv", "kind": "verified_unpublished", "group": "versions", "scope": "all"},
    )
    assert csv_response.status_code == 200
    assert "text/csv" in csv_response.headers["content-type"]
    assert "attachment" in csv_response.headers["content-disposition"]
    assert "v2" in csv_response.text
    assert "/data/secret" not in csv_response.text
    assert "/srv/media" not in csv_response.text

    json_response = client.get(
        f"/api/library/libraries/{library_id}/exceptions/export",
        params={"format": "json", "group": "versions", "scope": "all"},
    )
    assert json_response.status_code == 200
    exported = json.loads(json_response.text)
    assert exported["total"] == 3
    assert all("source_path" not in item for item in exported["items"])

    client.cookies.clear()
    assert client.get(f"/api/library/libraries/{library_id}/exceptions").status_code == 401


def test_unknown_cleanup_is_an_open_cleanup_exception(client, admin):
    library_id, file_id, _active_job, _failed_job = _seed(client)

    async def mark_unknown():
        async with client.app.state.db.write() as session:
            row = await session.get(LibraryFile, file_id)
            assert row is not None
            row.cleanup_state = "unknown"
            row.cleanup_reason = "moved object disappeared during unlink"

    client.portal.call(mark_unknown)
    body = client.get(
        f"/api/library/libraries/{library_id}/exceptions",
        params={"group": "versions", "kind": "cleanup_issue", "scope": "open"},
    ).json()
    reasons = {item["reason_code"] for item in body["items"]}
    assert "cleanup_unknown" in reasons
    assert all(item["kind"] == "cleanup_issue" for item in body["items"])
    detail = client.get(f"/api/library/libraries/{library_id}/exceptions/{file_id}").json()
    assert detail["plan"]["reason_code"] in {"cleanup_unknown", "quarantine_conflict", "source_retained"}
