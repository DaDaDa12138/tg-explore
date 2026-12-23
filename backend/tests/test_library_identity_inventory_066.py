"""066: identity inventory classifies local evidence with stable reasons.

The seed below is one library with every classification branch represented:
complete evidence (including a signed negative send_random_id), every conflict
reason, every insufficient reason, legacy material, not-applicable rows and a
deleted row that must never be counted.
"""
from __future__ import annotations

from datetime import datetime

from app.db.models import Account, Library, LibraryFile, LibraryPart

CHANNEL = 777001


def _setup(client):
    response = client.post("/api/auth/setup", json={"username": "admin", "password": "supersecret123"})
    assert response.status_code == 200, response.text


def _part(fid, version, idx=0, offset=0, length=10, **overrides):
    values = dict(
        file_id=fid,
        version_uuid=version,
        idx=idx,
        offset=offset,
        length=length,
        message_id=9000 + fid * 10 + idx,
        channel_id=CHANNEL,
        document_id=8000 + fid * 10 + idx,
        document_size=length,
        remote_account_id=1,
        send_random_id=-(fid * 10 + idx + 1),
        status="verified",
        send_state="sent",
    )
    values.update(overrides)
    return LibraryPart(**values)


def _seed(client, tmp_path):
    async def run():
        async with client.app.state.db.write() as session:
            session.add(Account(id=1, phone="+10000000666", status="online", paused=False))
            await session.flush()
            session.add(Library(id=1, name="inv-066", account_id=1, channel_id=CHANNEL, root=str(tmp_path)))
            session.add(Library(id=2, name="inv-066-empty", account_id=1, channel_id=777002, root=str(tmp_path)))
            await session.flush()

            files = []
            parts = []

            def add(fid, *, size=10, version="v", status="done", part_count=1, deleted=False):
                files.append(
                    LibraryFile(
                        id=fid,
                        library_id=1,
                        rel_path=f"f{fid}.bin",
                        name=f"f{fid}.bin",
                        size=size,
                        version_uuid=version,
                        status=status,
                        part_count=part_count,
                        deleted_at=datetime(2026, 1, 1) if deleted else None,
                    )
                )

            # 1/2/25/28: complete local evidence (negative random, sent, min int64, multi-part).
            add(1)
            parts.append(_part(1, "v", send_random_id=-5))
            add(2)
            parts.append(_part(2, "v", status="sent", send_random_id=-1))
            add(25)
            parts.append(_part(25, "v", send_random_id=-(2**63)))
            add(28, size=20, part_count=2)
            parts.append(_part(28, "v", 0, 0, 10))
            parts.append(_part(28, "v", 1, 10, 10))

            # 3/4: document size missing / document identity missing.
            add(3)
            parts.append(_part(3, "v", document_size=None))
            add(4)
            parts.append(_part(4, "v", document_id=None, document_size=None))

            # 5/6: send random id missing / zero.
            add(5)
            parts.append(_part(5, "v", send_random_id=None))
            add(6)
            parts.append(_part(6, "v", send_random_id=0))

            # 7/8/9/10/27: layout and count conflicts.
            add(7, part_count=2)
            parts.append(_part(7, "v", 0, 0, 10))
            add(8, part_count=2)
            parts.append(_part(8, "v", 0, 0, 5))
            parts.append(_part(8, "v", 1, 10, 5))
            add(9, part_count=2)
            parts.append(_part(9, "v", 0, 0, 5))
            parts.append(_part(9, "v", 2, 5, 5))
            add(10, part_count=2)
            parts.append(_part(10, "v", 0, 0, 5))
            parts.append(_part(10, "v", 1, 5, 5, message_id=9100))
            add(27, size=20)
            parts.append(_part(27, "v", 0, 0, 10))

            # 11/12/13/14: channel, account, binding, message conflicts.
            add(11)
            parts.append(_part(11, "v", channel_id=777999))
            add(12)
            parts.append(_part(12, "v", remote_account_id=2))
            add(13)
            parts.append(_part(13, "v", remote_account_id=None))
            add(14)
            parts.append(_part(14, "v", message_id=0))

            # 15/16: part status / send state.
            add(15)
            parts.append(_part(15, "v", status="failed"))
            add(16)
            parts.append(_part(16, "v", send_state="unknown"))

            # 17/18/19: file-level statuses.
            add(17, status="failed", part_count=0)
            add(18, status="skipped", part_count=0)
            add(19, status="uploading", part_count=0)

            # 20/21: legacy material and true zero-byte file.
            add(20, version="")
            parts.append(
                _part(20, "", document_size=None, send_random_id=None, remote_account_id=None, send_state="")
            )
            add(21, size=0, version="", part_count=0)

            # 22: current version has no parts, an old version still has some.
            add(22, version="v22", part_count=1)
            parts.append(_part(22, "v21"))
            # 23: no parts at all.
            add(23, version="v23", part_count=1)
            # 24: deleted row must be invisible.
            add(24, deleted=True)
            parts.append(_part(24, "v"))
            # 26: unknown part count with one real part.
            add(26, part_count=0)
            parts.append(_part(26, "v", 0, 0, 10))

            session.add_all(files)
            await session.flush()
            session.add_all(parts)
        await session.commit()

    client.portal.call(run)


EXPECTED = {
    1: ("complete", "complete_identity_evidence"),
    2: ("complete", "complete_identity_evidence"),
    25: ("complete", "complete_identity_evidence"),
    28: ("complete", "complete_identity_evidence"),
    3: ("conflict", "document_size_mismatch"),
    7: ("conflict", "part_count_mismatch"),
    8: ("conflict", "layout_invalid"),
    9: ("conflict", "layout_invalid"),
    10: ("conflict", "duplicate_message"),
    11: ("conflict", "channel_mismatch"),
    12: ("conflict", "account_mismatch"),
    14: ("conflict", "message_id_invalid"),
    27: ("conflict", "layout_invalid"),
    4: ("insufficient", "document_identity_missing"),
    5: ("insufficient", "send_identity_missing"),
    6: ("insufficient", "send_identity_missing"),
    13: ("insufficient", "account_binding_missing"),
    15: ("insufficient", "part_not_delivered"),
    16: ("insufficient", "send_state_unconfirmed"),
    17: ("insufficient", "failed_candidate"),
    22: ("insufficient", "current_version_parts_missing"),
    23: ("insufficient", "parts_missing"),
    26: ("insufficient", "part_count_unknown"),
    20: ("legacy", "legacy_material"),
    18: ("not_applicable", "skipped_by_rule"),
    19: ("not_applicable", "not_archived_yet"),
    21: ("not_applicable", "zero_byte_file"),
}


def test_every_reason_and_partition_adds_up(client, tmp_path):
    _setup(client)
    _seed(client, tmp_path)
    response = client.get("/api/library/libraries/1/identity-inventory?limit=200")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["read_only"] is True
    assert body["remote_probe"] is False
    assert body["rules_version"] == "identity-inventory-066"
    assert body["total"] == 27
    assert body["matched"] == 27
    assert body["returned"] == 27
    assert body["filters"] == {"category": None, "reason": None}

    items = {item["file_id"]: item for item in body["items"]}
    assert 24 not in items
    assert set(items) == set(EXPECTED)
    for fid, (category, reason) in EXPECTED.items():
        assert (items[fid]["category"], items[fid]["reason"]) == (category, reason), (fid, items[fid])
    assert items[22]["other_version_parts"] == 1
    assert items[1]["other_version_parts"] == 0
    assert items[1]["strong_evidence"] is True
    assert items[3]["strong_evidence"] is False
    assert items[1]["verified_at"] is not None or items[1]["verified_at"] is None

    summary = body["summary"]
    assert summary["total"] == 27
    assert summary["categories"] == {
        "complete": 4,
        "insufficient": 10,
        "conflict": 9,
        "legacy": 1,
        "not_applicable": 3,
    }
    assert sum(summary["categories"].values()) == body["total"]
    assert sum(row["count"] for row in summary["reasons"]) == body["total"]
    reason_counts = {row["reason"]: row["count"] for row in summary["reasons"]}
    assert reason_counts["layout_invalid"] == 3
    assert reason_counts["send_identity_missing"] == 2
    assert reason_counts["complete_identity_evidence"] == 4
    assert summary["strong_evidence"] == 4
    identity = summary["identity"]
    assert identity["confirmed"] == 4
    assert identity["legacy_unknown"] == 1
    assert identity["insufficient"] == 10
    assert identity["conflict"] == 9
    assert identity["unknown"] == identity["insufficient"] + identity["conflict"]
    assert identity["not_applicable"] == 3
    assert (
        identity["confirmed"]
        + identity["legacy_unknown"]
        + identity["insufficient"]
        + identity["conflict"]
        + identity["not_applicable"]
        == body["total"]
    )
    for part in ("document_id", "document_size"):
        assert sum(summary[part].values()) == body["total"]
    assert sum(summary["material"].values()) == body["total"]
    assert summary["material"]["legacy"] == 1
    assert summary["material"]["current"] == 20
    assert summary["material"]["unknown"] == 2
    assert summary["material"]["not_applicable"] == 4

    rendered = str(body)
    for leaked in ("777001", "9010", "8010", "v21", "v22", "v23", "-11", "-251"):
        assert leaked not in rendered, leaked


def test_filters_paginate_and_reject_unknown_values(client, tmp_path):
    _setup(client)
    _seed(client, tmp_path)

    conflict = client.get("/api/library/libraries/1/identity-inventory?category=conflict&limit=200").json()
    assert conflict["matched"] == 9
    assert conflict["returned"] == 9
    assert {item["category"] for item in conflict["items"]} == {"conflict"}
    assert conflict["summary"]["total"] == 27

    reason = client.get("/api/library/libraries/1/identity-inventory?reason=send_identity_missing").json()
    assert reason["matched"] == 2
    assert [item["file_id"] for item in reason["items"]] == [5, 6]
    assert reason["filters"] == {"category": None, "reason": "send_identity_missing"}

    none = client.get(
        "/api/library/libraries/1/identity-inventory?category=complete&reason=send_identity_missing"
    ).json()
    assert none["matched"] == 0
    assert none["items"] == []

    legacy = client.get("/api/library/libraries/1/identity-inventory?category=legacy").json()
    assert legacy["matched"] == 1
    assert legacy["items"][0]["file_id"] == 20

    page1 = client.get("/api/library/libraries/1/identity-inventory?limit=5&offset=0").json()
    page2 = client.get("/api/library/libraries/1/identity-inventory?limit=5&offset=5").json()
    assert [item["file_id"] for item in page1["items"]] == [1, 2, 3, 4, 5]
    assert [item["file_id"] for item in page2["items"]] == [6, 7, 8, 9, 10]
    assert page1["total"] == page2["total"] == 27
    assert page2["returned"] == 5
    beyond = client.get("/api/library/libraries/1/identity-inventory?limit=5&offset=500").json()
    assert beyond["returned"] == 0
    assert beyond["matched"] == 27
    assert beyond["total"] == 27

    assert client.get("/api/library/libraries/1/identity-inventory?reason=nope").status_code == 422
    assert client.get("/api/library/libraries/1/identity-inventory?category=nope").status_code == 422
    assert client.get("/api/library/libraries/1/identity-inventory?limit=201").status_code == 422
    assert client.get("/api/library/libraries/1/identity-inventory?limit=0").status_code == 422
    assert client.get("/api/library/libraries/1/identity-inventory?offset=-1").status_code == 422


def test_empty_library_and_cache_refresh(client, tmp_path):
    _setup(client)
    _seed(client, tmp_path)

    empty = client.get("/api/library/libraries/2/identity-inventory").json()
    assert empty["total"] == 0
    assert empty["matched"] == 0
    assert empty["items"] == []
    assert empty["summary"]["categories"] == {
        "complete": 0,
        "insufficient": 0,
        "conflict": 0,
        "legacy": 0,
        "not_applicable": 0,
    }
    assert empty["summary"]["reasons"] == []
    assert empty["generated_at"]

    async def add_one():
        async with client.app.state.db.write() as session:
            session.add(
                LibraryFile(
                    id=90,
                    library_id=2,
                    rel_path="new.bin",
                    name="new.bin",
                    size=10,
                    version_uuid="v90",
                    status="done",
                    part_count=1,
                )
            )
            await session.flush()
            session.add(_part(90, "v90", channel_id=777002))
        await session.commit()

    client.portal.call(add_one)
    cached = client.get("/api/library/libraries/2/identity-inventory").json()
    assert cached["total"] == 0
    refreshed = client.get("/api/library/libraries/2/identity-inventory?refresh=true").json()
    assert refreshed["total"] == 1
    assert refreshed["summary"]["strong_evidence"] == 1
    after = client.get("/api/library/libraries/2/identity-inventory").json()
    assert after["total"] == 1


def test_scope_and_auth(client, tmp_path):
    assert client.get("/api/library/libraries/1/identity-inventory").status_code == 401
    _setup(client)
    _seed(client, tmp_path)
    assert client.get("/api/library/libraries/1/identity-inventory?account_id=2").status_code == 403
    assert client.get("/api/library/libraries/1/identity-inventory?account_id=1").status_code == 200
    assert client.get("/api/library/libraries/999/identity-inventory").status_code == 404
