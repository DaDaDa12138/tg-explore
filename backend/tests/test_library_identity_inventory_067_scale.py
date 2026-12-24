"""067: 20k synthetic library scale check for identity inventory pushdown.

Records query plan, fetched page rows, SQL count, latency, RSS and event-loop lag.
Set TGCOPY_SCALE_OUT to persist the JSON record for the iteration report.
"""
from __future__ import annotations

import asyncio
import json
import os
import time
from datetime import datetime, timezone
from pathlib import Path

from app.db.models import Account, Library, LibraryFile, LibraryPart
from app.library import identity_inventory as inv
from sqlalchemy import event, insert

CHANNEL = 777102
COUNT = 20_000


def _rss_bytes() -> int:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmRSS:"):
            return int(line.split()[1]) * 1024
    return 0


def _hwm_bytes() -> int:
    for line in Path("/proc/self/status").read_text().splitlines():
        if line.startswith("VmHWM:"):
            return int(line.split()[1]) * 1024
    return 0


def _setup(client):
    response = client.post("/api/auth/setup", json={"username": "admin", "password": "supersecret123"})
    assert response.status_code == 200, response.text


def _seed_scale(client, tmp_path, count=COUNT):
    now = datetime.now(timezone.utc).replace(tzinfo=None)

    async def run():
        async with client.app.state.db.write() as session:
            session.add(Account(id=1, phone="+10000000669", status="online", paused=False))
            await session.flush()
            session.add(Library(id=1, name="inv-067-scale", account_id=1, channel_id=CHANNEL, root=str(tmp_path)))
            await session.flush()
            for start in range(1, count + 1, 2000):
                end = min(count, start + 1999)
                await session.execute(
                    insert(LibraryFile),
                    [
                        dict(
                            id=fid,
                            library_id=1,
                            rel_path=f"s{fid}.bin",
                            name=f"s{fid}.bin",
                            size=10,
                            version_uuid="v",
                            status="done",
                            part_count=1,
                            created_at=now,
                            updated_at=now,
                        )
                        for fid in range(start, end + 1)
                    ],
                )
                await session.execute(
                    insert(LibraryPart),
                    [
                        dict(
                            file_id=fid,
                            version_uuid="v",
                            idx=0,
                            offset=0,
                            length=10,
                            message_id=9000 + fid,
                            channel_id=CHANNEL,
                            document_id=8000 + fid,
                            document_size=10,
                            remote_account_id=1,
                            send_random_id=-(fid + 1),
                            status="verified",
                            send_state="sent",
                            created_at=now,
                            updated_at=now,
                        )
                        for fid in range(start, end + 1)
                    ],
                )
        await session.commit()

    client.portal.call(run)


def test_identity_inventory_scale_20k(client, tmp_path, monkeypatch):
    _setup(client)
    _seed_scale(client, tmp_path)
    inv.clear_cache()

    mapped = 0
    real_map = inv._row_from_mapping

    def counting_map(row):
        nonlocal mapped
        mapped += 1
        return real_map(row)

    monkeypatch.setattr(inv, "_row_from_mapping", counting_map)

    statements: list[tuple[str, object]] = []

    def capture(conn, cursor, statement, parameters, context, executemany):
        if "inv_classified" in statement:
            statements.append((statement, parameters))

    sync_engine = client.app.state.db.engine.sync_engine
    event.listen(sync_engine, "before_cursor_execute", capture)

    rss_before = _rss_bytes()
    hwm_before = _hwm_bytes()

    async def measure():
        lags: list[float] = []
        stop = False

        async def ticker():
            while not stop:
                started = time.perf_counter()
                await asyncio.sleep(0.01)
                lags.append(max(0.0, time.perf_counter() - started - 0.01))

        task = asyncio.create_task(ticker())
        try:
            async with client.app.state.db.read() as session:
                started = time.perf_counter()
                result = await inv.load_inventory_page(
                    session,
                    1,
                    1,
                    CHANNEL,
                    1,
                    category=None,
                    reason=None,
                    limit=1,
                    offset=COUNT - 1,
                    refresh=True,
                )
                latency = time.perf_counter() - started
        finally:
            stop = True
            await task
        return result, latency, max(lags) if lags else 0.0

    (summary, items, matched, generated_at, stale), latency, max_lag = client.portal.call(measure)
    event.remove(sync_engine, "before_cursor_execute", capture)

    assert summary.total == COUNT
    assert matched == COUNT
    assert [item.file_id for item in items] == [COUNT]
    assert stale is False
    assert mapped == 1
    assert len(statements) <= 4

    page_statements = [(s, p) for s, p in statements if "LIMIT" in s.upper() and "OFFSET" in s.upper()]
    assert len(page_statements) == 1

    async def explain_all():
        plans = []
        async with client.app.state.db.read() as session:
            conn = await session.connection()
            for statement, parameters in statements:
                result = await conn.exec_driver_sql("EXPLAIN QUERY PLAN " + statement, parameters)
                plans.append(
                    {
                        "sql": " ".join(statement.split())[:400],
                        "has_page": "LIMIT" in statement.upper() and "OFFSET" in statement.upper(),
                        "plan": [list(row)[3] for row in result.all()],
                    }
                )
        return plans

    plans = client.portal.call(explain_all)
    page_plan = next(p for p in plans if p["has_page"])
    assert any("library_files" in line for line in page_plan["plan"])
    # Window partitioning uses a temp B-tree inside SQLite; only one page row is
    # materialised in Python (checked above), which is the pushdown contract.
    assert any("TEMP B-TREE" in line for line in page_plan["plan"]), page_plan

    record = {
        "fixture": "identity-inventory-067-scale",
        "files": COUNT,
        "parts": COUNT,
        "page": {"limit": 1, "offset": COUNT - 1},
        "query": {
            "select_count": len(statements),
            "page_sql": page_plan["sql"],
            "plans": plans,
        },
        "rows": {
            "summary_total": summary.total,
            "matched": matched,
            "page_rows_materialized": mapped,
            "fetch_batch": 1,
            "rows_scanned": COUNT,
        },
        "latency_ms": round(latency * 1000, 2),
        "event_loop_lag_max_ms": round(max_lag * 1000, 2),
        "rss_before_bytes": rss_before,
        "rss_peak_bytes": max(hwm_before, _hwm_bytes()),
        "rss_after_bytes": _rss_bytes(),
        "cache": {
            "summary_entries": len(inv._SUMMARY_CACHE),
            "page_entries": len(inv._PAGE_CACHE),
        },
    }
    out = os.environ.get("TGCOPY_SCALE_OUT")
    if out:
        Path(out).write_text(json.dumps(record, ensure_ascii=False, indent=2) + "\n")
    print("IDENTITY_INVENTORY_SCALE_067", json.dumps(record, ensure_ascii=False))
    assert latency < 10.0
    assert max_lag < 1.0
