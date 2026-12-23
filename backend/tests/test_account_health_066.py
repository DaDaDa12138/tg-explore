"""Iteration 066 B3: bounded anomaly selection, honest flood state, query budget."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

from app.db.models import Account, Delivery, Destination, Route, Source
from app.utils import now, utc_iso
from sqlalchemy import event, insert


async def _noop_stop():
    return None


def _setup(client):
    response = client.post("/api/auth/setup", json={"username": "admin", "password": "supersecret123"})
    assert response.status_code == 200, response.text
    return client.cookies.get("tgc_csrf")


def _base(client, *, accounts: int = 1):
    async def run():
        stamp = now()
        async with client.app.state.db.write() as session:
            for aid in range(1, accounts + 1):
                session.add(Account(id=aid, phone=f"+1000000000{aid}", status="online", paused=False))
            session.add(Source(id=1, account_id=1, channel_id=111, title="src", baselined=True))
            session.add(Destination(id=1, account_id=1, channel_id=500, title="dest", can_post=True))
            session.add(Route(id=1, account_id=1, source_id=1, destination_id=1, mode="forward", enabled=True))
            await session.flush()
        return stamp

    return client.portal.call(run)


def _delivery_row(**overrides):
    row = {
        "route_id": 1,
        "source_id": 1,
        "src_channel_id": 111,
        "dst_channel_id": 500,
        "strategy": "forward",
        "origin": "live",
        "status": "skipped",
        "attempts": 0,
        "busy_ms": 0,
        "down_bytes": 0,
        "up_bytes": 0,
    }
    row.update(overrides)
    return row


def _insert(client, rows):
    async def run():
        async with client.app.state.db.write() as session:
            await session.execute(insert(Delivery), rows)

    client.portal.call(run)


def test_skipped_backlog_does_not_crowd_out_anomalies(client):
    _setup(client)
    stamp = _base(client)
    async def run():
        async with client.app.state.db.write() as session:
            session.add_all(
                [
                    Delivery(
                        id=1,
                        route_id=1,
                        source_id=1,
                        src_channel_id=111,
                        src_msg_id=1001,
                        dst_channel_id=500,
                        status="pending",
                        attempts=2,
                        error="FLOOD_WAIT: 需等待 30s",
                        next_attempt_at=stamp + timedelta(seconds=30),
                        updated_at=stamp - timedelta(seconds=10),
                    ),
                    Delivery(
                        id=2,
                        route_id=1,
                        source_id=1,
                        src_channel_id=111,
                        src_msg_id=1002,
                        dst_channel_id=500,
                        status="failed",
                        attempts=8,
                        error="RPC_ERROR: upstream detail must not leak",
                        updated_at=stamp - timedelta(seconds=20),
                    ),
                    Delivery(
                        id=3,
                        route_id=1,
                        source_id=1,
                        src_channel_id=111,
                        src_msg_id=1003,
                        dst_channel_id=500,
                        status="failed",
                        attempts=2,
                        error="SESSION_REVOKED: 登录状态失效",
                        updated_at=stamp - timedelta(seconds=30),
                    ),
                    Delivery(
                        id=4,
                        route_id=1,
                        source_id=1,
                        src_channel_id=111,
                        src_msg_id=1004,
                        dst_channel_id=500,
                        status="failed",
                        attempts=1,
                        error="RPC_ERROR: transient",
                        updated_at=stamp - timedelta(seconds=40),
                    ),
                ]
            )
            await session.flush()

    client.portal.call(run)
    backlog = []
    for index in range(12308):
        if index < 6000:
            error = "AD: 广告规则拦截"
        elif index < 9000:
            error = "FILTERED: 规则过滤"
        elif index < 10000:
            error = "PROTECTED: 频道禁止转发"
        elif index < 11000:
            error = "SKIPPED: 手动跳过"
        elif index < 11500:
            error = "source message no longer exists"
        else:
            error = None
        backlog.append(
            _delivery_row(
                src_msg_id=10_000 + index,
                status="skipped",
                error=error,
                attempts=0,
                next_attempt_at=stamp,
                updated_at=stamp + timedelta(seconds=1),
                received_at=stamp,
            )
        )
    _insert(client, backlog)

    health = client.get("/api/accounts").json()[0]["health"]
    recent_ids = [item["delivery_id"] for item in health["recent"]]
    assert recent_ids[:4] == [1, 2, 3, 4], recent_ids[:10]
    assert health["recent"][0]["category"] == "retry_cooldown"
    assert health["recent"][0]["label"] == "Telegram 限流"
    assert health["recent"][1]["category"] == "failed_exhausted"
    assert health["recent"][2]["category"] == "failed_permanent"
    assert health["recent"][3]["category"] == "failed_history"
    assert len(health["recent"]) == 20
    # skipped rows must never be reported as a generic delivery failure
    assert all(item["label"] != "投递失败" for item in health["recent"])
    unknown = [item for item in health["recent"] if item["category"] == "skipped_unknown"]
    assert unknown, health["recent"]
    assert unknown[0]["label"] == "原因未知的跳过"

    delivery = health["delivery"]
    assert delivery["failed"] == 3
    assert delivery["exhausted"] == 1
    assert delivery["permanent"] == 1
    assert delivery["history_failed"] == 1
    assert delivery["skipped_filtered"] == 9000
    assert delivery["skipped_protected"] == 1000
    assert delivery["skipped_manual"] == 1000
    assert delivery["skipped_source_gone"] == 500
    assert delivery["skipped_unknown"] == 808
    assert delivery["cooldown"] == 1
    assert delivery["due"] == 0
    assert delivery["waiting"] == 0
    assert delivery["next_retry_state"] == "cooldown"
    assert delivery["next_retry_at"] == utc_iso(stamp + timedelta(seconds=30))

    history = health["history"]
    assert history["failed"] == 3
    assert history["exhausted"] == 1
    assert history["permanent"] == 1
    assert history["history_failed"] == 1
    assert history["actionable"] == 3
    assert "3" in history["label"]
    # current retry exists -> retrying; the failed stock is the other axis
    assert health["state"] == "retrying"
    assert "失败" not in health["label"]


def test_history_failures_are_not_current_service_failure(client):
    _setup(client)
    stamp = _base(client)
    rows = [
        _delivery_row(
            src_msg_id=2000 + index,
            status="failed",
            attempts=1,
            error="RPC_ERROR: historical",
            next_attempt_at=stamp,
            updated_at=stamp,
            received_at=stamp,
        )
        for index in range(5)
    ]
    rows += [
        _delivery_row(
            src_msg_id=3000 + index,
            status="failed",
            attempts=8,
            error="RPC_ERROR: exhausted",
            next_attempt_at=stamp,
            updated_at=stamp,
            received_at=stamp,
        )
        for index in range(2)
    ]
    _insert(client, rows)

    health = client.get("/api/accounts").json()[0]["health"]
    assert health["state"] == "ok"
    assert health["label"] == "当前投递正常"
    assert health["delivery"]["failed"] == 7
    assert health["delivery"]["exhausted"] == 2
    assert health["delivery"]["history_failed"] == 5
    assert health["history"]["failed"] == 7
    assert health["history"]["actionable"] == 7
    assert "7" in health["history"]["label"]
    # failures stay in the database: the endpoint never clears them
    detail = client.get("/api/deliveries/1", params={"account_id": 1})
    assert detail.status_code == 200
    assert detail.json()["status"] == "failed"


def test_flood_observation_survives_older_history_and_ignores_slow_mode(client):
    _setup(client)
    stamp = _base(client)
    rows = [
        _delivery_row(
            id=1,
            src_msg_id=1001,
            status="pending",
            attempts=1,
            error="FLOOD_WAIT: 需等待 42s",
            next_attempt_at=stamp + timedelta(seconds=42),
            updated_at=stamp - timedelta(seconds=1000),
            received_at=stamp - timedelta(seconds=1000),
        ),
        _delivery_row(
            id=2,
            src_msg_id=1002,
            status="pending",
            attempts=1,
            error="SLOW_MODE: 目标频道慢速模式，需等待 10s",
            next_attempt_at=stamp + timedelta(seconds=10),
            updated_at=stamp - timedelta(seconds=10),
            received_at=stamp - timedelta(seconds=10),
        ),
    ]
    rows += [
        _delivery_row(
            src_msg_id=5000 + index,
            status="skipped",
            error="AD: 广告规则拦截",
            attempts=0,
            next_attempt_at=stamp,
            updated_at=stamp - timedelta(seconds=5),
            received_at=stamp - timedelta(seconds=5),
        )
        for index in range(30)
    ]
    _insert(client, rows)

    health = client.get("/api/accounts").json()[0]["health"]
    assert health["flood"]["last_observed_seconds"] == 42
    assert health["flood"]["last_observed_at"] == utc_iso(stamp - timedelta(seconds=1000))
    assert health["flood"]["active"] is None
    assert health["flood"]["label"] == "当前限流状态未知"
    slow = [item for item in health["recent"] if item["delivery_id"] == 2]
    assert slow and slow[0]["kind"] == "slow_mode"
    assert slow[0]["label"] == "目标频道慢速模式"
    assert slow[0]["flood_seconds"] == 10

    from app.telegram.health import classify_delivery_error

    assert classify_delivery_error("SLOW_MODE: 目标频道慢速模式，需等待 10s") == (
        "slow_mode",
        "目标频道慢速模式",
    )
    assert classify_delivery_error("目标频道慢速模式，需等待 10s") == (
        "slow_mode",
        "目标频道慢速模式",
    )


def test_retry_categories_and_real_next_retry(client):
    _setup(client)
    stamp = _base(client)
    rows = [
        _delivery_row(
            id=1,
            src_msg_id=1001,
            status="pending",
            attempts=2,
            error="NETWORK: timeout",
            next_attempt_at=stamp - timedelta(seconds=60),
            updated_at=stamp - timedelta(seconds=30),
            received_at=stamp - timedelta(seconds=90),
        ),
        _delivery_row(
            id=2,
            src_msg_id=1002,
            status="pending",
            attempts=2,
            error=None,
            next_attempt_at=stamp + timedelta(seconds=120),
            updated_at=stamp - timedelta(seconds=20),
            received_at=stamp - timedelta(seconds=90),
        ),
        _delivery_row(
            id=3,
            src_msg_id=1003,
            status="pending",
            attempts=2,
            error="FLOOD_WAIT: 需等待 90s",
            next_attempt_at=stamp + timedelta(seconds=90),
            updated_at=stamp - timedelta(seconds=10),
            received_at=stamp - timedelta(seconds=90),
        ),
        _delivery_row(
            id=4,
            src_msg_id=1004,
            status="pending",
            attempts=0,
            error=None,
            next_attempt_at=stamp - timedelta(seconds=5),
            updated_at=stamp,
            received_at=stamp,
        ),
    ]
    _insert(client, rows)

    health = client.get("/api/accounts").json()[0]["health"]
    delivery = health["delivery"]
    assert delivery["due"] == 1
    assert delivery["waiting"] == 1
    assert delivery["cooldown"] == 1
    assert delivery["retrying"] == 3
    assert delivery["ready_since"] == utc_iso(stamp - timedelta(seconds=60))
    assert delivery["next_retry_at"] == utc_iso(stamp + timedelta(seconds=90))
    assert delivery["next_retry_state"] == "ready"
    assert health["state"] == "retrying"
    assert "已到期" in health["label"]
    recent = health["recent"]
    assert [item["delivery_id"] for item in recent[:3]] == [1, 3, 2]
    assert recent[0]["category"] == "retry_due"
    assert recent[0]["label"] == "网络错误"
    assert recent[1]["category"] == "retry_cooldown"
    assert recent[2]["category"] == "retry_waiting"
    assert recent[2]["label"] == "等待重试"
    assert recent[0]["attempts"] == 2
    assert all(item["delivery_id"] != 4 for item in recent)


def test_flood_source_picks_the_longer_window(client):
    _setup(client)
    _base(client)
    runtimes = client.app.state.runtimes.runtimes

    async def set_db(seconds: int):
        async with client.app.state.db.write() as session:
            account = await session.get(Account, 1)
            account.flood_until = now() + timedelta(seconds=seconds)

    client.portal.call(set_db, 30)
    runtime = SimpleNamespace(
        flood_until=now() + timedelta(seconds=60),
        throttled_for=lambda: 60.0,
        max_upload_bytes=2_000_000_000,
        last_event_at=None,
        last_heartbeat_at=None,
        _started=True,
        sensitive_enabled=False,
        sender=None,
        stop=_noop_stop,
    )
    runtimes[1] = runtime
    health = client.get("/api/accounts").json()[0]["health"]
    assert health["flood"]["active"] is True
    assert health["flood"]["source"] == "runtime"
    assert health["flood"]["remaining_seconds"] >= 55
    assert health["flood"]["label"] == "当前限流冷却中"

    # A shorter in-memory window must not hide the longer persisted cooldown.
    runtime.flood_until = now() + timedelta(seconds=5)
    runtime.throttled_for = lambda: 5.0
    health = client.get("/api/accounts").json()[0]["health"]
    assert health["flood"]["source"] == "database"
    assert health["flood"]["remaining_seconds"] >= 25

    # Runtime alive without a window: we know there is no current cooldown.
    runtimes[1] = SimpleNamespace(
        flood_until=None,
        throttled_for=lambda: 0.0,
        max_upload_bytes=2_000_000_000,
        last_event_at=None,
        last_heartbeat_at=None,
        _started=True,
        sensitive_enabled=False,
        sender=None,
        stop=_noop_stop,
    )
    client.portal.call(set_db, 0)
    async def clear_db():
        async with client.app.state.db.write() as session:
            account = await session.get(Account, 1)
            account.flood_until = None

    client.portal.call(clear_db)
    health = client.get("/api/accounts").json()[0]["health"]
    assert health["flood"]["active"] is False
    assert health["flood"]["label"] == "未观察到限流"
    assert health["flood"]["last_observed_seconds"] is None
    assert health["flood"]["last_observed_at"] is None


def test_query_count_is_constant_with_more_accounts(client):
    _setup(client)
    _base(client, accounts=3)
    engine = client.app.state.db.engine.sync_engine
    statements: list[str] = []

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", before_cursor_execute)
    try:
        response = client.get("/api/accounts")
    finally:
        event.remove(engine, "before_cursor_execute", before_cursor_execute)
    assert response.status_code == 200
    selects = [
        sql
        for sql in statements
        if sql.lstrip().upper().startswith("SELECT") and "sqlite_" not in sql
    ]
    assert len(selects) <= 10, len(selects)
    deliveries = [sql for sql in selects if "FROM deliveries" in sql or "FROM deliveries " in sql]
    assert len(deliveries) <= 4, len(deliveries)
    sources = [sql for sql in selects if "FROM sources" in sql]
    assert len(sources) <= 2, len(sources)


def test_large_synthetic_fixture_is_bounded_and_scoped(client):
    import time

    _setup(client)
    stamp = _base(client, accounts=2)
    async def add_second_account():
        async with client.app.state.db.write() as session:
            session.add(Source(id=2, account_id=2, channel_id=222, title="src2", baselined=True))
            session.add(Destination(id=2, account_id=2, channel_id=600, title="dest2", can_post=True))
            session.add(Route(id=2, account_id=2, source_id=2, destination_id=2, mode="forward", enabled=True))

    client.portal.call(add_second_account)
    # 500 sources for account 2, 37k deliveries spread across both accounts.
    source_rows = [
        {
            "id": 100 + index,
            "account_id": 2,
            "channel_id": 10_000 + index,
            "title": f"source-{index}",
            "baselined": True,
        }
        for index in range(498)
    ]
    rows = []
    for index in range(18_500):
        rows.append(
            _delivery_row(
                route_id=1,
                source_id=1,
                src_msg_id=50_000 + index,
                status="skipped",
                error="AD: 广告规则拦截",
                attempts=0,
                next_attempt_at=stamp,
                updated_at=stamp,
                received_at=stamp,
            )
        )
    for index in range(18_500):
        rows.append(
            _delivery_row(
                route_id=2,
                source_id=2,
                src_msg_id=70_000 + index,
                status="skipped",
                error="FILTERED: 规则过滤",
                attempts=0,
                next_attempt_at=stamp,
                updated_at=stamp,
                received_at=stamp,
            )
        )
    rows.append(
        _delivery_row(
            route_id=2,
            source_id=2,
            src_msg_id=90_001,
            status="pending",
            attempts=1,
            error="FLOOD_WAIT: 需等待 20s",
            next_attempt_at=stamp + timedelta(seconds=20),
            updated_at=stamp - timedelta(seconds=5),
            received_at=stamp,
        )
    )
    rows.append(
        _delivery_row(
            route_id=2,
            source_id=2,
            src_msg_id=90_002,
            status="failed",
            attempts=8,
            error="RPC_ERROR: exhausted",
            next_attempt_at=stamp,
            updated_at=stamp - timedelta(seconds=6),
            received_at=stamp,
        )
    )
    async def bulk():
        async with client.app.state.db.write() as session:
            session.add_all(
                [
                    Source(
                        id=row["id"],
                        account_id=row["account_id"],
                        channel_id=row["channel_id"],
                        title=row["title"],
                        baselined=True,
                    )
                    for row in source_rows
                ]
            )
            await session.execute(insert(Delivery), rows)

    client.portal.call(bulk)

    started = time.perf_counter()
    body = client.get("/api/accounts").json()
    elapsed = time.perf_counter() - started
    print(f"\n[perf] 37k deliveries / 500 sources / 2 accounts: {elapsed:.3f}s")
    assert elapsed < 5.0, elapsed
    by_id = {item["id"]: item for item in body}
    assert by_id[2]["sources"] == 499
    assert by_id[1]["sources"] == 1
    health = by_id[2]["health"]
    assert health["recent"][0]["delivery_id"] == 37001
    assert health["recent"][1]["delivery_id"] == 37002
    assert health["delivery"]["skipped_filtered"] == 18_500
    assert health["delivery"]["cooldown"] == 1
    assert health["delivery"]["exhausted"] == 1
    assert by_id[1]["health"]["delivery"]["skipped_filtered"] == 18_500
    assert by_id[1]["health"]["recent"] == [] or by_id[1]["health"]["recent"][0]["category"] == "skipped_filtered"


def test_query_plans_use_indexes(client):
    _setup(client)
    _base(client, accounts=2)
    engine = client.app.state.db.engine.sync_engine
    statements: list[str] = []

    def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", before_cursor_execute)
    try:
        response = client.get("/api/accounts")
    finally:
        event.remove(engine, "before_cursor_execute", before_cursor_execute)
    assert response.status_code == 200
    selects = [s for s in statements if s.lstrip().upper().startswith("SELECT") and "sqlite_" not in s]
    async_engine = client.app.state.db.engine

    async def explain(sql: str):
        placeholders = sql.count("?") + sql.count(":")
        async with async_engine.connect() as conn:
            result = await conn.exec_driver_sql(
                "EXPLAIN QUERY PLAN " + sql, tuple([None] * placeholders)
            )
            return [row[-1] for row in result.fetchall()]

    plans = [(sql, client.portal.call(explain, sql)) for sql in selects]
    delivery_plans = [plan for sql, plan in plans if "FROM deliveries" in sql]
    assert len(delivery_plans) >= 4, len(delivery_plans)
    lines = [line for plan in delivery_plans for line in plan]
    # Every delivery access must use an index; no full table scan is allowed.
    assert not any(line.strip() == "SCAN deliveries" for line in lines), lines
    assert all("SCAN deliveries" not in line or "INDEX" in line for line in lines), lines
    # The bounded selections read status ranges from ix_deliveries_updated.
    assert any("ix_deliveries_updated" in line for line in lines), lines
