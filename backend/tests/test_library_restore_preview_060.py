"""060: read-only manifest restore preview, exact-generation downloads and report."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime

import pytest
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
    LibraryPart,
    LibraryRemoteProbe,
)
from app.library import restore_preview

MANIFEST_FORMAT = "tgcopy-library-manifest/1"
T1 = datetime(2026, 12, 21, 1, 2, 3)
T2 = datetime(2026, 12, 21, 1, 2, 4)
TP = datetime(2026, 12, 21, 1, 2, 5)


def _part(idx, offset, length, message_id, *, document_id=9000):
    part = {
        "idx": idx,
        "offset": offset,
        "length": length,
        "message_id": message_id,
        "channel_id": 7001,
        "document_id": document_id,
        "document_dc_id": 2,
        "document_size": length,
        "remote_account_id": 1,
    }
    if document_id is None:
        for key in ("document_id", "document_dc_id", "document_size", "remote_account_id"):
            part.pop(key, None)
    return part


def _file(path, *, size=10, sha="1" * 64, version="00000000-0000-4000-8000-000000000000", parts=None, provenance="original_local_bound"):
    return {
        "rel_path": path,
        "size": size,
        "sha256": sha,
        "hash_provenance": provenance,
        "version_uuid": version,
        "mime": "video/x-matroska",
        "part_count": len(parts or []),
        "parts": parts if parts is not None else [_part(0, 0, size, 100 + size)],
    }


def _payload(library_id, job_id, generation, uuid, created_at, files):
    data = {
        "format": MANIFEST_FORMAT,
        "library_id": library_id,
        "library_name": "恢复预演库",
        "job_id": job_id,
        "manifest_uuid": uuid,
        "generation": generation,
        "created_at": created_at,
        "files": files,
    }
    return json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True)


def _generation(job_id, generation, payload, uuid, created_at, *, state="sent"):
    raw = payload.encode("utf-8")
    return LibraryManifestGeneration(
        job_id=job_id,
        generation=generation,
        uuid=uuid,
        payload=payload,
        sha256=hashlib.sha256(raw).hexdigest(),
        size=len(raw),
        source_hash="f" * 64,
        manifest_created_at=created_at,
        state=state,
        message_id=5000 + generation,
        document_id=6000 + generation,
        peer_id=7001,
        document_dc_id=2,
        document_size=len(raw),
    )


def _seed(client):
    async def seed():
        async with client.app.state.db.write() as session:
            account = Account(phone="+10006000", status="online")
            session.add(account)
            await session.flush()
            library = Library(
                name="恢复预演库", account_id=account.id, channel_id=7001,
                root="/srv/restore-root", verify_mode="sample",
            )
            other = Library(
                name="另一恢复库", account_id=account.id, channel_id=7002,
                root="/srv/other-restore-root", verify_mode="sample",
            )
            session.add_all([library, other])
            await session.flush()

            ledger_job = LibraryJob(
                library_id=library.id, kind="upload", status="done",
                manifest_state="sent", manifest_generation=2,
                manifest_uuid="11111111-1111-4111-8111-111111111111", manifest_created_at=T2,
                manifest_payload="", manifest_sha256="", manifest_size=0,
            )
            pointer_job = LibraryJob(
                library_id=library.id, kind="upload", status="done",
                manifest_state="sent", manifest_generation=1,
                manifest_uuid="33333333-3333-4333-8333-333333333333", manifest_created_at=TP,
            )
            session.add_all([ledger_job, pointer_job])
            await session.flush()

            unchanged_file = LibraryFile(
                library_id=library.id, job_id=ledger_job.id, rel_path="unchanged.mkv",
                name="unchanged.mkv", media_kind="video", size=10, mtime_ns=1,
                sha256="1" * 64, hash_provenance="original_local_bound",
                version_uuid="00000000-0000-4000-8000-000000000001", status=LIB_FILE_DONE, part_count=1,
                cleanup_state="retained", cleanup_reason="",
            )
            conflict_file = LibraryFile(
                library_id=library.id, job_id=ledger_job.id, rel_path="conflict.mkv",
                name="conflict.mkv", media_kind="video", size=20, mtime_ns=1,
                sha256="2" * 64, hash_provenance="original_local_bound",
                version_uuid="00000000-0000-4000-8000-000000000002", status=LIB_FILE_DONE, part_count=1,
                cleanup_state="retained", cleanup_reason="",
            )
            unknown_file = LibraryFile(
                library_id=library.id, job_id=ledger_job.id, rel_path="unknown.mkv",
                name="unknown.mkv", media_kind="video", size=30, mtime_ns=1,
                sha256="4" * 64, hash_provenance="original_local_bound",
                version_uuid="00000000-0000-4000-8000-000000000003", status=LIB_FILE_DONE, part_count=1,
                cleanup_state="retained", cleanup_reason="",
            )
            deleted_file = LibraryFile(
                library_id=library.id, job_id=ledger_job.id, rel_path="local-deleted.mkv",
                name="local-deleted.mkv", media_kind="video", size=40, mtime_ns=1,
                sha256="5" * 64, hash_provenance="original_local_bound",
                version_uuid="00000000-0000-4000-8000-000000000008", status=LIB_FILE_DONE, part_count=1,
                cleanup_state="retained", cleanup_reason="", deleted_at=T1,
            )
            session.add_all([unchanged_file, conflict_file, unknown_file, deleted_file])
            await session.flush()
            session.add_all([
                LibraryFileVersion(
                    file_id=unchanged_file.id, version_uuid="00000000-0000-4000-8000-000000000001", job_id=ledger_job.id,
                    size=10, sha256="1" * 64, hash_provenance="original_local_bound",
                    state="current", published_at=T1,
                ),
                LibraryFileVersion(
                    file_id=conflict_file.id, version_uuid="00000000-0000-4000-8000-000000000002", job_id=ledger_job.id,
                    size=20, sha256="2" * 64, hash_provenance="original_local_bound",
                    state="current", published_at=T1,
                ),
                LibraryFileVersion(
                    file_id=unknown_file.id, version_uuid="00000000-0000-4000-8000-000000000003", job_id=ledger_job.id,
                    size=30, sha256="4" * 64, hash_provenance="original_local_bound",
                    state="current", published_at=T1,
                ),
                LibraryPart(
                    file_id=unchanged_file.id, idx=0, version_uuid="00000000-0000-4000-8000-000000000001",
                    offset=0, length=10, message_id=110, channel_id=7001,
                    document_id=9001, document_dc_id=2, document_size=10, remote_account_id=account.id,
                ),
                LibraryPart(
                    file_id=conflict_file.id, idx=0, version_uuid="00000000-0000-4000-8000-000000000002",
                    offset=0, length=20, message_id=120, channel_id=7001,
                    document_id=9002, document_dc_id=2, document_size=20, remote_account_id=account.id,
                ),
                LibraryPart(
                    file_id=unknown_file.id, idx=0, version_uuid="00000000-0000-4000-8000-000000000003",
                    offset=0, length=30, message_id=130, channel_id=7001,
                    document_id=9003, document_dc_id=2, document_size=30, remote_account_id=account.id,
                ),
            ])

            first_files = [
                _file("unchanged.mkv", size=10, sha="1" * 64, version="00000000-0000-4000-8000-000000000001",
                      parts=[_part(0, 0, 10, 110, document_id=9001)]),
                _file("conflict.mkv", size=20, sha="3" * 64, version="00000000-0000-4000-8000-000000000002",
                      parts=[_part(0, 0, 20, 120, document_id=9002)]),
                _file("unknown.mkv", size=30, sha="4" * 64, version="00000000-0000-4000-8000-000000000003",
                      parts=[_part(0, 0, 30, 130, document_id=None)]),
                _file("added.mkv", size=50, sha="6" * 64, version="00000000-0000-4000-8000-000000000004",
                      parts=[_part(0, 0, 50, 150, document_id=9005)]),
                _file("dup.mkv", size=60, sha="7" * 64, version="00000000-0000-4000-8000-000000000005",
                      parts=[_part(0, 0, 60, 160, document_id=9006)]),
                _file("dup.mkv", size=60, sha="7" * 64, version="00000000-0000-4000-8000-000000000005",
                      parts=[_part(0, 0, 60, 160, document_id=9006)]),
                {"rel_path": "invalid.mkv", "size": 70, "sha256": "not-a-sha", "version_uuid": "00000000-0000-4000-8000-000000000006",
                 "parts": [_part(0, 0, 70, 170, document_id=9007)]},
                _file("nosha.mkv", size=80, sha="", version="00000000-0000-4000-8000-000000000007",
                      parts=[_part(0, 0, 80, 180, document_id=9008)]),
                _file("local-deleted.mkv", size=40, sha="5" * 64, version="00000000-0000-4000-8000-000000000008",
                      parts=[_part(0, 0, 40, 140, document_id=9004)]),
                {"rel_path": "tombstone.mkv", "tombstone": True},
            ]
            payload1 = _payload(library.id, ledger_job.id, 1, "22222222-2222-4222-8222-222222222222", "2026-12-21T01:02:03Z", first_files)
            payload2 = _payload(
                library.id, ledger_job.id, 2, "11111111-1111-4111-8111-111111111111", "2026-12-21T01:02:04Z",
                [
                    _file("unchanged.mkv", size=10, sha="1" * 64, version="00000000-0000-4000-8000-000000000001",
                          parts=[_part(0, 0, 10, 110, document_id=9001)]),
                    _file("gen2-only.mkv", size=90, sha="8" * 64, version="00000000-0000-4000-8000-000000000009",
                          parts=[_part(0, 0, 90, 190, document_id=9009)]),
                ],
            )
            payloadp = _payload(
                library.id, pointer_job.id, 1, "33333333-3333-4333-8333-333333333333", "2026-12-21T01:02:05Z",
                [_file("pointer-added.mkv", size=100, sha="9" * 64, version="00000000-0000-4000-8000-00000000000a",
                       parts=[_part(0, 0, 100, 200, document_id=9010)])],
            )
            gen1 = _generation(ledger_job.id, 1, payload1, "22222222-2222-4222-8222-222222222222", T1)
            gen2 = _generation(ledger_job.id, 2, payload2, "11111111-1111-4111-8111-111111111111", T2)
            session.add_all([gen1, gen2])
            pointer_job.manifest_payload = payloadp
            pointer_job.manifest_sha256 = hashlib.sha256(payloadp.encode("utf-8")).hexdigest()
            pointer_job.manifest_size = len(payloadp.encode("utf-8"))
            await session.flush()
            return {
                "library_id": library.id,
                "other_id": other.id,
                "account_id": account.id,
                "ledger_job": ledger_job.id,
                "pointer_job": pointer_job.id,
                "gen1": gen1.id,
                "gen2": gen2.id,
                "payload1": payload1,
                "payload2": payload2,
                "payloadp": payloadp,
                "sha1": gen1.sha256,
                "sha2": gen2.sha256,
                "shap": pointer_job.manifest_sha256,
            }

    return client.portal.call(seed)


def _identity(ids, which="gen1"):
    if which == "gen1":
        return {
            "source": "ledger", "generation_id": ids["gen1"], "job_id": ids["ledger_job"],
            "generation": 1, "expected_uuid": "22222222-2222-4222-8222-222222222222", "expected_sha256": ids["sha1"],
        }
    if which == "gen2":
        return {
            "source": "ledger", "generation_id": ids["gen2"], "job_id": ids["ledger_job"],
            "generation": 2, "expected_uuid": "11111111-1111-4111-8111-111111111111", "expected_sha256": ids["sha2"],
        }
    return {
        "source": "job_pointer", "job_id": ids["pointer_job"], "generation": 1,
        "expected_uuid": "33333333-3333-4333-8333-333333333333", "expected_sha256": ids["shap"],
    }


def _counts(client):
    from sqlalchemy import func, select

    async def read():
        async with client.app.state.db.read() as session:
            return {
                model.__tablename__: int(
                    (await session.execute(select(func.count()).select_from(model))).scalar_one()
                )
                for model in (
                    LibraryJob, LibraryFile, LibraryFileVersion, LibraryPart,
                    LibraryManifestGeneration, LibraryFileCheck,
                    LibraryRemoteProbe, LibraryArchiveReviewEvent,
                )
            }

    return client.portal.call(read)


def test_restore_manifest_list_preview_download_and_report(client, admin):
    ids = _seed(client)
    before = _counts(client)
    headers = {"x-csrf-token": admin}
    base = f"/api/library/libraries/{ids['library_id']}"

    listed = client.get(f"{base}/restore-manifests", params={"limit": 2})
    assert listed.status_code == 200, listed.text
    body = listed.json()
    assert body["summary"]["total"] == 3
    assert body["summary"]["ledger"] == 2
    assert body["summary"]["sent"] == 2
    assert body["summary"]["pointer_only"] == 1
    assert body["summary"]["preview_ready"] == 3
    assert body["pagination"]["total"] == 3
    assert body["pagination"]["has_more"] is True
    assert len(body["items"]) == 2
    assert body["pagination"]["next_cursor"]
    assert all("payload" not in item for item in body["items"])
    assert all(item["checksum_state"] == "unverified" for item in body["items"])
    assert MANIFEST_FORMAT not in json.dumps(body, ensure_ascii=False)

    page2 = client.get(f"{base}/restore-manifests", params={"limit": 2, "cursor": body["pagination"]["next_cursor"]})
    assert page2.status_code == 200, page2.text
    assert len(page2.json()["items"]) == 1
    assert page2.json()["pagination"]["has_more"] is False
    all_ids = [item["generation_id"] for item in body["items"] + page2.json()["items"]]
    assert sorted(x for x in all_ids if x is not None) == sorted([ids["gen1"], ids["gen2"]])

    ledger_list = client.get(f"{base}/restore-manifests", params={"source": "ledger", "state": "sent"})
    assert ledger_list.status_code == 200
    assert ledger_list.json()["pagination"]["total"] == 2
    pointer_list = client.get(f"{base}/restore-manifests", params={"source": "job_pointer"})
    assert pointer_list.status_code == 200
    assert pointer_list.json()["pagination"]["total"] == 1
    assert pointer_list.json()["items"][0]["source"] == "job_pointer"
    by_job = client.get(f"{base}/restore-manifests", params={"job_id": ids["ledger_job"]})
    assert by_job.json()["pagination"]["total"] == 2
    bad_state = client.get(f"{base}/restore-manifests", params={"state": "nonsense"})
    assert bad_state.status_code == 422

    preview = client.post(f"{base}/restore-preview", json=_identity(ids, "gen1"), headers=headers)
    assert preview.status_code == 200, preview.text
    report = preview.json()
    assert report["report_version"] == 1
    assert report["material"]["checksum_state"] == "verified"
    assert report["material"]["payload_bytes"] == len(ids["payload1"].encode("utf-8"))
    assert report["verification"]["bytes_verified"] is True
    assert report["verification"]["size_ok"] is True
    assert report["verification"]["sha256_ok"] is True
    assert report["verification"]["scope_ok"] is True
    assert report["verification"]["counts_consistent"] is True
    assert report["verification"]["raw_entries"] == 10
    assert report["verification"]["parsed_files"] == 7
    assert report["verification"]["tombstones"] == 1
    assert report["verification"]["duplicate_entries"] == 1
    assert report["verification"]["invalid_entries"] == 1
    assert report["verification"]["cpu_worker"]["mode"] == "owned_thread_pool"
    assert report["verification"]["cpu_worker"]["concurrency"] >= 1
    assert report["verification"]["cpu_worker"]["python_audit"] is False
    summary = report["summary"]
    assert summary["classified"] == 8
    assert summary["unchanged"] == 1
    assert summary["conflicts"] == 2
    assert summary["unknown"] == 2
    assert summary["added"] == 1
    assert summary["deleted_markers"] == 2
    assert summary["missing"] == 0
    assert summary["invalid"] == 1
    assert summary["duplicate_entries"] == 1
    assert summary["parser_errors"] == 2
    assert report["result"] == "review"
    by_path = {item["rel_path"]: item for item in report["items"]}
    assert by_path["unchanged.mkv"]["category"] == "unchanged"
    assert by_path["unchanged.mkv"]["existing"]["file_id"] is not None
    assert by_path["conflict.mkv"]["category"] == "conflicts"
    assert any(r["code"] == "sha256_mismatch" for r in by_path["conflict.mkv"]["reasons"])
    assert by_path["unknown.mkv"]["category"] == "unknown"
    assert any(r["code"] == "missing_part_document_id" for r in by_path["unknown.mkv"]["reasons"])
    assert by_path["nosha.mkv"]["category"] == "unknown"
    assert by_path["added.mkv"]["category"] == "added"
    assert by_path["dup.mkv"]["category"] == "conflicts"
    assert any(r["code"] == "duplicate_path" for r in by_path["dup.mkv"]["reasons"])
    assert by_path["local-deleted.mkv"]["category"] == "deleted_markers"
    assert by_path["tombstone.mkv"]["category"] == "deleted_markers"
    assert len(report["invalid_items"]) == 1
    assert report["invalid_items"][0]["rel_path"] == "invalid.mkv"
    assert "/srv/" not in json.dumps(report, ensure_ascii=False)
    assert "sent 状态仅表示" in " ".join(report["limitations"])

    # The historical generation remains independently previewable.
    preview2 = client.post(f"{base}/restore-preview", json=_identity(ids, "gen2"), headers=headers)
    assert preview2.status_code == 200, preview2.text
    report2 = preview2.json()
    assert report2["material"]["generation"] == 2
    assert report2["summary"]["added"] == 1
    assert report2["summary"]["unchanged"] == 1
    assert {item["rel_path"] for item in report2["items"]} == {"gen2-only.mkv", "unchanged.mkv"}
    assert report2["summary"]["conflicts"] == 0

    pointer = client.post(f"{base}/restore-preview", json=_identity(ids, "pointer"), headers=headers)
    assert pointer.status_code == 200, pointer.text
    reportp = pointer.json()
    assert reportp["material"]["source"] == "job_pointer"
    assert reportp["material"]["generation"] == 1
    assert reportp["summary"]["added"] == 1
    assert reportp["items"][0]["rel_path"] == "pointer-added.mkv"
    assert any("任务指针" in note for note in reportp["limitations"])

    download = client.get(
        f"{base}/restore-manifests/download",
        params=_identity(ids, "gen1"),
    )
    assert download.status_code == 200, download.text
    assert download.content == ids["payload1"].encode("utf-8")
    assert download.headers["content-type"].startswith("application/json")
    assert "attachment" in download.headers["content-disposition"]
    assert "library-ledger-job-" in download.headers["content-disposition"]
    assert "private" in download.headers["cache-control"] and "no-store" in download.headers["cache-control"]
    assert download.headers["x-content-type-options"] == "nosniff"

    report_download = client.get(f"{base}/restore-preview/report", params=_identity(ids, "gen1"))
    assert report_download.status_code == 200, report_download.text
    downloaded_report = json.loads(report_download.content)
    assert downloaded_report["summary"] == report["summary"]
    assert downloaded_report["material"]["checksum_state"] == "verified"
    assert "restore-report.json" in report_download.headers["content-disposition"]
    assert "no-store" in report_download.headers["cache-control"]

    # Both preview and downloads are read-only; nothing is queued or written.
    assert _counts(client) == before


def test_restore_preview_rejects_wrong_scope_changed_material_and_corruption(client, admin):
    ids = _seed(client)
    headers = {"x-csrf-token": admin}
    base = f"/api/library/libraries/{ids['library_id']}"

    other = f"/api/library/libraries/{ids['other_id']}"
    assert client.post(f"{other}/restore-preview", json=_identity(ids, "gen1"), headers=headers).status_code == 404
    assert client.get(f"{other}/restore-manifests/download", params=_identity(ids, "gen1")).status_code == 404

    bad_job = _identity(ids, "gen1") | {"job_id": ids["ledger_job"] + 1}
    assert client.post(f"{base}/restore-preview", json=bad_job, headers=headers).status_code == 409
    bad_gen = _identity(ids, "gen1") | {"generation": 9}
    assert client.post(f"{base}/restore-preview", json=bad_gen, headers=headers).status_code == 409
    bad_uuid = _identity(ids, "gen1") | {"expected_uuid": "moved-uuid"}
    assert client.post(f"{base}/restore-preview", json=bad_uuid, headers=headers).status_code == 409
    bad_sha = _identity(ids, "gen1") | {"expected_sha256": "0" * 64}
    assert client.post(f"{base}/restore-preview", json=bad_sha, headers=headers).status_code == 409

    ledger_available = {
        "source": "job_pointer", "job_id": ids["ledger_job"], "generation": 2,
        "expected_uuid": "11111111-1111-4111-8111-111111111111", "expected_sha256": ids["sha2"],
    }
    response = client.post(f"{base}/restore-preview", json=ledger_available, headers=headers)
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "ledger_available"

    moved_pointer = _identity(ids, "pointer") | {"generation": 2}
    assert client.post(f"{base}/restore-preview", json=moved_pointer, headers=headers).status_code == 409

    invalid_source = _identity(ids, "gen1") | {"source": "cache"}
    assert client.post(f"{base}/restore-preview", json=invalid_source, headers=headers).status_code == 422

    # Corrupt the stored bytes without updating the recorded digest.
    async def corrupt():
        async with client.app.state.db.write() as session:
            gen = await session.get(LibraryManifestGeneration, ids["gen1"])
            gen.payload = gen.payload + " "
        return gen.payload

    corrupted = client.portal.call(corrupt)
    bad = client.post(f"{base}/restore-preview", json=_identity(ids, "gen1"), headers=headers)
    assert bad.status_code == 422, bad.text
    assert bad.json()["detail"]["code"] == "material_corrupt"
    assert client.get(f"{base}/restore-manifests/download", params=_identity(ids, "gen1")).status_code == 422
    assert client.get(f"{base}/restore-preview/report", params=_identity(ids, "gen1")).status_code == 422
    # The metadata list remains usable and does not hash payloads.
    assert client.get(f"{base}/restore-manifests").status_code == 200

    # Repair the digest but make the raw manifest point at another library.
    async def wrong_scope():
        async with client.app.state.db.write() as session:
            gen = await session.get(LibraryManifestGeneration, ids["gen1"])
            data = json.loads(corrupted)
            data["library_id"] = ids["other_id"]
            raw = json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True).encode("utf-8")
            gen.payload = raw.decode("utf-8")
            gen.sha256 = hashlib.sha256(raw).hexdigest()
            gen.size = len(raw)

    client.portal.call(wrong_scope)
    scoped_identity = _identity(ids, "gen1") | {"expected_sha256": ""}
    scoped = client.post(f"{base}/restore-preview", json=scoped_identity, headers=headers)
    assert scoped.status_code == 422, scoped.text
    assert scoped.json()["detail"]["code"] == "scope_mismatch"
    assert client.get(f"{base}/restore-manifests/download", params=scoped_identity).status_code == 422


def test_restore_preview_limits_and_invalid_queries(client, admin, monkeypatch):
    ids = _seed(client)
    headers = {"x-csrf-token": admin}
    base = f"/api/library/libraries/{ids['library_id']}"
    assert client.get("/api/library/libraries/999999/restore-manifests").status_code == 404
    assert client.get(f"{base}/restore-manifests", params={"source": "cache"}).status_code == 422

    monkeypatch.setattr(restore_preview, "MAX_MANIFEST_FILES", 2)
    too_many = client.post(f"{base}/restore-preview", json=_identity(ids, "gen1"), headers=headers)
    assert too_many.status_code == 422
    assert too_many.json()["detail"]["code"] == "manifest_too_many_files"
    monkeypatch.setattr(restore_preview, "MAX_MANIFEST_FILES", 10_000)

    monkeypatch.setattr(restore_preview, "MAX_MANIFEST_PARTS", 2)
    too_many_parts = client.post(f"{base}/restore-preview", json=_identity(ids, "gen1"), headers=headers)
    assert too_many_parts.status_code == 422
    assert too_many_parts.json()["detail"]["code"] == "manifest_too_many_parts"
    monkeypatch.setattr(restore_preview, "MAX_MANIFEST_PARTS", 50_000)

    monkeypatch.setattr(restore_preview, "MAX_MANIFEST_BYTES", 10)
    too_large = client.post(f"{base}/restore-preview", json=_identity(ids, "gen1"), headers=headers)
    assert too_large.status_code == 413
    assert too_large.json()["detail"]["code"] == "manifest_too_large"


@pytest.mark.parametrize("source", ["ledger", "job_pointer"])
def test_restore_preview_never_calls_telegram_or_mutates(client, admin, source):
    """The routes are pure DB reads even with no runtime manager available."""
    ids = _seed(client)
    headers = {"x-csrf-token": admin}
    base = f"/api/library/libraries/{ids['library_id']}"
    identity = _identity(ids, "gen1" if source == "ledger" else "pointer")
    before = _counts(client)
    response = client.post(f"{base}/restore-preview", json=identity, headers=headers)
    assert response.status_code == 200, response.text
    assert _counts(client) == before


def test_load_existing_does_not_borrow_legacy_or_non_current_parts(client):
    """A concrete current version must use exact parts, not legacy or old-version rows."""
    current_uuid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
    old_uuid = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

    async def seed():
        async with client.app.state.db.write() as session:
            account = Account(phone="+10006100", status="online")
            session.add(account)
            await session.flush()
            library = Library(
                name="legacy-parts", account_id=account.id, channel_id=8001,
                root="/srv/legacy-parts", verify_mode="sample",
            )
            session.add(library)
            await session.flush()
            current = LibraryFile(
                library_id=library.id, rel_path="current.mkv", name="current.mkv",
                size=10, sha256="a" * 64, version_uuid=current_uuid, status=LIB_FILE_DONE,
            )
            legacy = LibraryFile(
                library_id=library.id, rel_path="legacy.mkv", name="legacy.mkv",
                size=10, sha256="b" * 64, version_uuid="", status=LIB_FILE_DONE,
            )
            stale = LibraryFile(
                library_id=library.id, rel_path="stale.mkv", name="stale.mkv",
                size=10, sha256="c" * 64, version_uuid=current_uuid, status=LIB_FILE_DONE,
            )
            session.add_all([current, legacy, stale])
            await session.flush()
            session.add_all([
                LibraryFileVersion(file_id=current.id, version_uuid=current_uuid, state="current"),
                LibraryFileVersion(file_id=legacy.id, version_uuid="", state="current"),
                LibraryFileVersion(file_id=stale.id, version_uuid=current_uuid, state="current"),
                LibraryFileVersion(file_id=stale.id, version_uuid=old_uuid, state="superseded"),
                LibraryPart(
                    file_id=current.id, idx=0, version_uuid="", offset=0, length=10,
                    message_id=101, channel_id=8001,
                ),
                LibraryPart(
                    file_id=legacy.id, idx=0, version_uuid="", offset=0, length=10,
                    message_id=102, channel_id=8001,
                ),
                LibraryPart(
                    file_id=stale.id, idx=0, version_uuid=old_uuid, offset=0, length=10,
                    message_id=103, channel_id=8001,
                ),
            ])
            return library.id

    library_id = client.portal.call(seed)

    async def read():
        async with client.app.state.db.read() as session:
            rows = await restore_preview._load_existing(
                session, library_id, ["current.mkv", "legacy.mkv", "stale.mkv"],
            )
            return {row.rel_path: row for row in rows}

    rows = client.portal.call(read)
    assert rows["current.mkv"].part_map == ()
    assert rows["current.mkv"].versions == (current_uuid,)
    assert rows["legacy.mkv"].part_map == ((0, 0, 10, 102, 8001, 0, 0, 0, 0),)
    assert rows["stale.mkv"].part_map == ()
    assert set(rows["stale.mkv"].versions) == {current_uuid, old_uuid}
