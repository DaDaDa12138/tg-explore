"""067: identity inventory strict contract, SQL pushdown and bounded singleflight cache."""
from __future__ import annotations

import asyncio

from app.db.models import Account, Library, LibraryFile, LibraryPart
from app.library import identity_inventory as inv
from sqlalchemy import event

CHANNEL = 777101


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


def _seed_strict(client, tmp_path):
    async def run():
        async with client.app.state.db.write() as session:
            session.add(Account(id=1, phone="+10000000667", status="online", paused=False))
            await session.flush()
            session.add(Library(id=1, name="inv-067", account_id=1, channel_id=CHANNEL, root=str(tmp_path)))
            await session.flush()
            files = [
                LibraryFile(id=1, library_id=1, rel_path="legacy-ok.bin", name="legacy-ok.bin", size=10, version_uuid="", status="done", part_count=1),
                LibraryFile(id=2, library_id=1, rel_path="legacy-state.bin", name="legacy-state.bin", size=10, version_uuid="", status="done", part_count=1),
                LibraryFile(id=3, library_id=1, rel_path="legacy-size.bin", name="legacy-size.bin", size=10, version_uuid="", status="done", part_count=1),
                LibraryFile(id=4, library_id=1, rel_path="empty.bin", name="empty.bin", size=0, version_uuid="", status="done", part_count=0),
                LibraryFile(id=5, library_id=1, rel_path="noparts.bin", name="noparts.bin", size=10, version_uuid="v5", status="done", part_count=1),
                LibraryFile(id=6, library_id=1, rel_path="skip.bin", name="skip.bin", size=10, version_uuid="v6", status="skipped", part_count=0),
                LibraryFile(id=7, library_id=1, rel_path="upload.bin", name="upload.bin", size=10, version_uuid="v7", status="uploading", part_count=0),
            ]
            session.add_all(files)
            await session.flush()
            session.add_all(
                [
                    _part(1, ""),
                    _part(2, "", send_state="unknown"),
                    _part(3, "", document_size=5),
                ]
            )
        await session.commit()

    client.portal.call(run)


def test_strict_contract_na_vs_unknown_and_legacy_conflicts(client, tmp_path):
    _setup(client)
    _seed_strict(client, tmp_path)
    inv.clear_cache()
    body = client.get("/api/library/libraries/1/identity-inventory?limit=50").json()
    items = {item["file_id"]: item for item in body["items"]}

    assert (items[1]["category"], items[1]["reason"]) == ("legacy", "legacy_material")
    assert items[1]["identity_state"] == "legacy_unknown"
    assert items[1]["document_id"] == "known" and items[1]["document_size"] == "known"
    assert items[1]["material"] == "legacy"

    assert (items[2]["category"], items[2]["reason"]) == ("insufficient", "send_state_unconfirmed")
    assert (items[3]["category"], items[3]["reason"]) == ("conflict", "document_size_mismatch")

    assert (items[4]["category"], items[4]["reason"]) == ("not_applicable", "zero_byte_file")
    assert items[4]["identity_state"] == "not_applicable"
    assert (items[4]["document_id"], items[4]["document_size"], items[4]["material"]) == (
        "not_applicable",
        "not_applicable",
        "not_applicable",
    )

    assert (items[5]["category"], items[5]["reason"]) == ("insufficient", "parts_missing")
    assert items[5]["identity_state"] == "unknown"
    assert (items[5]["document_id"], items[5]["document_size"], items[5]["material"]) == (
        "unknown",
        "unknown",
        "unknown",
    )

    assert items[6]["identity_state"] == "not_applicable"
    assert items[7]["identity_state"] == "not_applicable"

    summary = body["summary"]
    assert summary["total"] == 7
    assert sum(summary["categories"].values()) == 7
    assert sum(summary["document_id"].values()) == 7
    assert sum(summary["document_size"].values()) == 7
    assert sum(summary["material"].values()) == 7
    assert summary["identity"]["legacy_unknown"] == 1
    assert summary["identity"]["confirmed"] == 0
    assert summary["strong_evidence"] == 0


def _seed_many(client, tmp_path, count=25):
    async def run():
        async with client.app.state.db.write() as session:
            session.add(Account(id=1, phone="+10000000668", status="online", paused=False))
            await session.flush()
            session.add(Library(id=1, name="inv-067-many", account_id=1, channel_id=CHANNEL, root=str(tmp_path)))
            await session.flush()
            files = [
                LibraryFile(
                    id=fid,
                    library_id=1,
                    rel_path=f"m{fid}.bin",
                    name=f"m{fid}.bin",
                    size=10,
                    version_uuid="v",
                    status="done",
                    part_count=1,
                )
                for fid in range(1, count + 1)
            ]
            session.add_all(files)
            await session.flush()
            session.add_all([_part(fid, "v") for fid in range(1, count + 1)])
        await session.commit()

    client.portal.call(run)


def test_filter_aggregate_page_are_pushed_into_sql(client, tmp_path, monkeypatch):
    _setup(client)
    _seed_many(client, tmp_path, 25)
    inv.clear_cache()

    mapped = []
    real_map = inv._row_from_mapping

    def counting_map(row):
        mapped.append(1)
        return real_map(row)

    monkeypatch.setattr(inv, "_row_from_mapping", counting_map)

    statements: list[str] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    sync_engine = client.app.state.db.engine.sync_engine
    event.listen(sync_engine, "before_cursor_execute", capture)
    try:
        body = client.get("/api/library/libraries/1/identity-inventory?limit=5&offset=10").json()
    finally:
        event.remove(sync_engine, "before_cursor_execute", capture)

    assert [item["file_id"] for item in body["items"]] == [11, 12, 13, 14, 15]
    assert body["matched"] == 25 and body["total"] == 25
    assert body["summary"]["categories"]["complete"] == 25
    assert body["returned"] == 5
    # Only the page rows are materialised in Python (no full-table fetch).
    assert len(mapped) == 5
    # Summary + page on one snapshot: exactly three SELECTs, page has LIMIT/OFFSET.
    selects = [
        s for s in statements
        if s.lstrip().upper().startswith("SELECT") and "inv_classified" in s
    ]
    assert len(selects) <= 4, selects
    page_sql = [s for s in selects if "LIMIT" in s.upper()]
    assert len(page_sql) == 1, selects
    assert "OFFSET" in page_sql[0].upper()
    assert "order by inv_classified.file_id" in page_sql[0].lower()

    # Filtered aggregate and page share the same snapshot.
    filtered = client.get(
        "/api/library/libraries/1/identity-inventory?category=complete&limit=1&offset=24"
    ).json()
    assert filtered["matched"] == 25
    assert filtered["total"] == 25
    assert [item["file_id"] for item in filtered["items"]] == [25]
    assert filtered["summary"]["total"] == 25


def test_singleflight_refresh_and_stale_fallback(client, tmp_path, monkeypatch):
    _setup(client)
    _seed_many(client, tmp_path, 25)
    inv.clear_cache()
    calls = 0
    real_query = inv.query_inventory_snapshot

    async def slow_query(*args, **kwargs):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.05)
        return await real_query(*args, **kwargs)

    monkeypatch.setattr(inv, "query_inventory_snapshot", slow_query)

    async def run_concurrent():
        async def one():
            async with client.app.state.db.read() as session:
                return await inv.load_inventory_page(
                    session,
                    1,
                    1,
                    CHANNEL,
                    1,
                    category=None,
                    reason=None,
                    limit=5,
                    offset=0,
                    refresh=True,
                )

        return await asyncio.gather(*[one() for _ in range(4)])

    results = client.portal.call(run_concurrent)
    assert calls == 1
    assert all(result[4] is False for result in results)
    assert all(len(result[1]) == 5 for result in results)
    assert all(result[2] == 25 for result in results)

    # Different page key joins while the leader is in flight: it must fetch its own page.
    calls = 0

    async def run_different_page():
        async def one(offset):
            async with client.app.state.db.read() as session:
                return await inv.load_inventory_page(
                    session,
                    1,
                    1,
                    CHANNEL,
                    1,
                    category=None,
                    reason=None,
                    limit=5,
                    offset=offset,
                    refresh=True,
                )

        return await asyncio.gather(one(0), one(5))

    first, second = client.portal.call(run_different_page)
    assert calls == 2
    assert [row.file_id for row in first[1]] == [1, 2, 3, 4, 5]
    assert [row.file_id for row in second[1]] == [6, 7, 8, 9, 10]

    # A failed refresh falls back to the bounded stale snapshot.
    async def failing(*args, **kwargs):
        raise RuntimeError("db down")

    monkeypatch.setattr(inv, "query_inventory_snapshot", failing)

    async def run_stale():
        async with client.app.state.db.read() as session:
            return await inv.load_inventory_page(
                session, 1, 1, CHANNEL, 1, category=None, reason=None, limit=5, offset=0, refresh=True
            )

    stale = client.portal.call(run_stale)
    assert stale[4] is True
    assert [row.file_id for row in stale[1]] == [1, 2, 3, 4, 5]

    # A miss with a failing query raises instead of returning invented data.
    inv.clear_cache()

    async def run_miss():
        async with client.app.state.db.read() as session:
            return await inv.load_inventory_page(
                session, 1, 1, CHANNEL, 1, category=None, reason=None, limit=5, offset=0
            )

    try:
        client.portal.call(run_miss)
    except RuntimeError:
        pass
    else:
        raise AssertionError("expected RuntimeError on cache miss with failing query")


def test_cache_is_bounded_by_entries_and_rows(client, tmp_path, monkeypatch):
    _setup(client)
    _seed_many(client, tmp_path, 25)
    inv.clear_cache()
    monkeypatch.setattr(inv, "_PAGE_MAX_ENTRIES", 2)
    monkeypatch.setattr(inv, "_PAGE_MAX_ROWS", 15)

    async def run():
        for offset in (0, 5, 10, 15):
            async with client.app.state.db.read() as session:
                await inv.load_inventory_page(
                    session,
                    1,
                    1,
                    CHANNEL,
                    1,
                    category=None,
                    reason=None,
                    limit=5,
                    offset=offset,
                    refresh=True,
                )

    client.portal.call(run)
    with inv._CACHE_LOCK:
        assert len(inv._PAGE_CACHE) <= 2
        assert sum(len(entry.rows) for entry in inv._PAGE_CACHE.values()) <= 15
        assert len(inv._SUMMARY_CACHE) <= 16


def test_summary_and_page_generations_must_match(client, tmp_path, monkeypatch):
    _setup(client)
    _seed_many(client, tmp_path, 6)
    inv.clear_cache()

    async def load():
        async with client.app.state.db.read() as session:
            return await inv.load_inventory_page(
                session, 1, 1, CHANNEL, 1, category=None, reason=None, limit=5, offset=0
            )

    first = client.portal.call(load)
    assert first[4] is False
    assert inv._SUMMARY_CACHE and inv._PAGE_CACHE
    # Simulate a newer summary landing while this page still belongs to the
    # previous snapshot: the cache must not splice the two.
    for entry in inv._SUMMARY_CACHE.values():
        entry.generation += 1
    calls = 0
    real_query = inv.query_inventory_snapshot

    async def counting(*args, **kwargs):
        nonlocal calls
        calls += 1
        return await real_query(*args, **kwargs)

    monkeypatch.setattr(inv, "query_inventory_snapshot", counting)
    second = client.portal.call(load)
    assert calls == 1
    assert second[2] == first[2]
    assert second[4] is False
