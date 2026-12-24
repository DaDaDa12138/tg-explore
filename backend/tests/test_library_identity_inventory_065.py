"""065: read-only legacy identity inventory never leaks remote identifiers."""
from __future__ import annotations

from app.db.models import Account, Library, LibraryFile, LibraryPart


def _setup(client):
    response = client.post("/api/auth/setup", json={"username": "admin", "password": "supersecret123"})
    assert response.status_code == 200, response.text
    return client.cookies.get("tgc_csrf")


def _seed(client, tmp_path):
    async def run():
        async with client.app.state.db.write() as session:
            account = Account(id=1, phone="+10000000651", status="online", paused=False)
            session.add(account)
            await session.flush()
            library = Library(
                id=1,
                name="inventory-library",
                account_id=account.id,
                channel_id=777001,
                root=str(tmp_path),
            )
            session.add(library)
            await session.flush()

            confirmed = LibraryFile(
                id=1,
                library_id=library.id,
                rel_path="a.bin",
                name="a.bin",
                size=10,
                version_uuid="v1",
                status="done",
                part_count=1,
            )
            incomplete = LibraryFile(
                id=2,
                library_id=library.id,
                rel_path="b.bin",
                name="b.bin",
                size=10,
                version_uuid="v2",
                status="done",
                part_count=1,
            )
            legacy = LibraryFile(
                id=3,
                library_id=library.id,
                rel_path="c.bin",
                name="c.bin",
                size=10,
                version_uuid="",
                status="done",
                part_count=1,
            )
            missing = LibraryFile(
                id=4,
                library_id=library.id,
                rel_path="d.bin",
                name="d.bin",
                size=10,
                version_uuid="v4",
                status="done",
                part_count=2,
            )
            empty = LibraryFile(
                id=5,
                library_id=library.id,
                rel_path="e.bin",
                name="e.bin",
                size=0,
                version_uuid="",
                status="done",
                part_count=0,
            )
            session.add_all([confirmed, incomplete, legacy, missing, empty])
            await session.flush()
            session.add_all(
                [
                    LibraryPart(
                        file_id=confirmed.id,
                        version_uuid="v1",
                        idx=0,
                        offset=0,
                        length=10,
                        message_id=9001,
                        channel_id=777001,
                        document_id=8001,
                        document_size=10,
                        remote_account_id=1,
                        send_random_id=7001,
                        status="sent",
                        send_state="sent",
                    ),
                    LibraryPart(
                        file_id=incomplete.id,
                        version_uuid="v2",
                        idx=0,
                        offset=0,
                        length=10,
                        message_id=9002,
                        channel_id=777001,
                        status="sent",
                    ),
                    LibraryPart(
                        file_id=legacy.id,
                        version_uuid="",
                        idx=0,
                        offset=0,
                        length=10,
                        message_id=9003,
                        channel_id=777001,
                        document_id=8003,
                        status="sent",
                    ),
                ]
            )
        await session.commit()

    client.portal.call(run)


def test_identity_inventory_is_bounded_aggregated_and_redacted(client, tmp_path):
    _setup(client)
    _seed(client, tmp_path)

    response = client.get(
        "/api/library/libraries/1/identity-inventory?account_id=1&limit=2&offset=0"
    )
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["read_only"] is True
    assert body["remote_probe"] is False
    assert body["total"] == 5
    assert body["returned"] == 2
    summary = body["summary"]
    assert summary["strong_evidence"] == 1
    assert body["rules_version"] == "identity-inventory-067"
    assert summary["identity"]["confirmed"] == 1
    assert summary["identity"]["legacy_unknown"] == 0
    assert summary["identity"]["unknown"] == 3
    assert summary["identity"]["not_applicable"] == 1
    assert summary["categories"] == {
        "complete": 1,
        "insufficient": 2,
        "conflict": 1,
        "legacy": 0,
        "not_applicable": 1,
    }
    assert summary["material"] == {
        "current": 2,
        "legacy": 1,
        "unknown": 1,
        "not_applicable": 1,
    }
    assert summary["document_id"]["known"] == 2
    assert summary["document_id"]["unknown"] == 2
    assert summary["document_id"]["not_applicable"] == 1
    assert summary["document_size"]["known"] == 1
    assert summary["document_size"]["unknown"] == 3
    assert summary["document_size"]["not_applicable"] == 1
    assert [item["file_id"] for item in body["items"]] == [1, 2]
    assert body["items"][0]["identity_state"] == "confirmed"
    assert body["items"][0]["category"] == "complete"
    assert body["items"][1]["identity_state"] == "unknown"
    assert body["items"][1]["category"] == "insufficient"
    rendered = str(body)
    for leaked in ("9001", "9002", "8001", "7001", "777001", "v1", "v2"):
        assert leaked not in rendered


def test_identity_inventory_scope_and_auth(client, tmp_path):
    assert client.get("/api/library/libraries/1/identity-inventory").status_code == 401
    _setup(client)
    _seed(client, tmp_path)
    assert client.get("/api/library/libraries/1/identity-inventory?account_id=2").status_code == 403
    assert client.get("/api/library/libraries/999/identity-inventory").status_code == 404
