"""Iteration 070 A: account source-issue workbench API.

Pins the endpoint contract: disjoint categories, account scope, literal search,
SQL-filtered stable pagination, ingest-identical effective rules, no raw error
text, and one read snapshot for summary/count/page.
"""
from __future__ import annotations

from app.db.models import Account, Destination, Folder, FolderSource, Route, Source
from app.telegram.health import source_issue
from app.utils import now
from sqlalchemy import event, select


def _seed_base(client):
    async def run():
        stamp = now()
        async with client.app.state.db.write() as session:
            session.add_all(
                [
                    Account(id=1, phone="+10000000001", status="online", paused=False),
                    Account(id=2, phone="+10000000002", status="online", paused=False),
                ]
            )
            session.add_all(
                [
                    Folder(id=10, account_id=1, folder_id=501, title="分组甲"),
                    Folder(id=11, account_id=1, folder_id=502, title="分组乙"),
                    Folder(id=20, account_id=2, folder_id=601, title="别家分组"),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    Source(
                        id=1, account_id=1, channel_id=101, title="同名频道",
                        enabled=True, unreadable=True, last_synced_at=None,
                        block_reason="This channel can't be displayed",
                    ),
                    Source(
                        id=2, account_id=1, channel_id=102, title="甲频道",
                        enabled=True, last_error="CHANNEL_PRIVATE: 频道不可访问",
                        last_synced_at=stamp, last_msg_id=50, head_msg_id=100,
                    ),
                    Source(
                        id=3, account_id=1, channel_id=103, title="乙频道",
                        enabled=True, unreadable=True, last_error="FLOOD_WAIT: 需等待 30s",
                        last_synced_at=stamp,
                    ),
                    Source(
                        id=4, account_id=1, channel_id=104, title="丙频道",
                        enabled=True, last_error="NETWORK: connection reset", last_synced_at=None,
                    ),
                    Source(id=5, account_id=1, channel_id=105, title="丁频道", enabled=False, unreadable=True),
                    Source(
                        id=6, account_id=1, channel_id=106, title="戊频道",
                        enabled=False, last_error="SLOW_MODE: 慢速模式", last_synced_at=stamp,
                    ),
                    Source(id=7, account_id=1, channel_id=107, title="己频道", enabled=False),
                    Source(id=8, account_id=1, channel_id=108, title="庚频道", enabled=True),
                    Source(
                        id=9, account_id=1, channel_id=109, title="辛频道",
                        enabled=True, last_error="读取失败：频道不可访问",
                        last_synced_at=stamp, last_msg_id=10, head_msg_id=10,
                    ),
                    Source(
                        id=20, account_id=2, channel_id=201, title="同名频道",
                        enabled=True, unreadable=True,
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    FolderSource(folder_id=10, source_id=1),
                    FolderSource(folder_id=10, source_id=2),
                    FolderSource(folder_id=11, source_id=3),
                    FolderSource(folder_id=20, source_id=20),
                ]
            )
        return stamp

    return client.portal.call(run)


def _ids(body):
    return [row["id"] for row in body["items"]]


def test_summary_categories_and_raw_error_redaction(client, admin):
    _seed_base(client)
    response = client.get("/api/accounts/1/source-issues")
    assert response.status_code == 200, response.text
    body = response.json()

    assert body["schema_version"] == "tgcopy-source-issues-1"
    assert body["account_id"] == 1
    assert body["category"] == "active"
    assert body["limit"] == 25 and body["offset"] == 0
    assert body["total"] == 5 and body["has_more"] is False
    assert _ids(body) == [1, 2, 3, 4, 9]

    assert body["summary"] == {
        "sources_total": 9,
        "active": 5,
        "unreadable": 2,
        "read_error": 3,
        "disabled": 2,
        "all": 7,
        "sources_with_errors": 4,
        "unreadable_sources": 2,
    }

    # No raw persisted error sentence / code leaves the server.
    text = response.text
    for needle in ("CHANNEL_PRIVATE", "FLOOD_WAIT", "SLOW_MODE", "NETWORK:", "connection reset", "需等待"):
        assert needle not in text, needle

    rows = {row["id"]: row for row in body["items"]}
    assert rows[1]["category"] == "unreadable"
    assert rows[1]["code"] == "unreadable"
    assert rows[1]["label"] == "频道历史不可读"
    assert rows[1]["error_code"] is None and rows[1]["error_label"] is None
    assert "block_reason" not in rows[1]
    assert rows[1]["block_code"] == "restricted"
    assert rows[1]["block_label"] == "频道受限（原因未分类）"

    assert rows[2]["category"] == "read_error"
    assert rows[2]["code"] == "channel_unavailable"
    assert rows[2]["label"] == "频道不可访问"
    assert rows[2]["error_code"] == "channel_unavailable"

    # An unreadable source can still carry its own last_error classification.
    assert rows[3]["category"] == "unreadable"
    assert rows[3]["code"] == "unreadable"
    assert rows[3]["error_code"] == "rate_limit"
    assert rows[3]["error_label"] == "Telegram 限流"

    # A non-prefixed Chinese error is classified by text, not by the latest row.
    assert rows[9]["code"] == "channel_unavailable"
    assert rows[9]["error_code"] == "channel_unavailable"

    # record_updated_at is the row's updated_at, never a failure timestamp claim.
    assert rows[2]["record_updated_at"] is not None
    assert rows[2]["last_synced_at"] is not None
    assert rows[4]["last_synced_at"] is None


def test_category_tabs_partition_and_paginate_stably(client, admin):
    _seed_base(client)
    expected = {
        "active": [1, 2, 3, 4, 9],
        "unreadable": [1, 3],
        "read_error": [2, 4, 9],
        "disabled": [5, 6],
        "all": [1, 2, 3, 4, 5, 6, 9],
    }
    for category, ids in expected.items():
        response = client.get("/api/accounts/1/source-issues", params={"category": category})
        assert response.status_code == 200, response.text
        body = response.json()
        assert _ids(body) == ids, category
        assert body["total"] == len(ids)
        # Tabs are account-wide counts; they do not move with the filter.
        assert body["summary"]["all"] == 7
        assert body["summary"]["active"] == 5

    page1 = client.get("/api/accounts/1/source-issues", params={"category": "all", "limit": 2}).json()
    page2 = client.get("/api/accounts/1/source-issues", params={"category": "all", "limit": 2, "offset": 2}).json()
    page4 = client.get("/api/accounts/1/source-issues", params={"category": "all", "limit": 2, "offset": 6}).json()
    assert _ids(page1) == [1, 2] and page1["total"] == 7 and page1["has_more"] is True
    assert _ids(page2) == [3, 4] and page2["total"] == 7 and page2["has_more"] is True
    assert _ids(page4) == [9] and page4["total"] == 7 and page4["has_more"] is False

    beyond = client.get("/api/accounts/1/source-issues", params={"category": "all", "offset": 100}).json()
    assert beyond["items"] == [] and beyond["total"] == 7 and beyond["has_more"] is False


def test_reason_filter_matches_classifier_and_rejects_unknown_values(client, admin):
    _seed_base(client)
    expected = {
        "unreadable": [1, 3, 5],
        "rate_limit": [3],
        "slow_mode": [6],
        "channel_unavailable": [2, 9],
        "network": [4],
        "permission": [],
        "session": [],
        "filtered": [],
        "protected": [],
        "catchup_failed": [],
    }
    for reason, ids in expected.items():
        body = client.get(
            "/api/accounts/1/source-issues", params={"category": "all", "reason": reason}
        ).json()
        assert _ids(body) == ids, reason
        assert body["total"] == len(ids)
        assert body["reason"] == reason

    # Reason filter combines with category and search.
    combined = client.get(
        "/api/accounts/1/source-issues",
        params={"category": "active", "reason": "unreadable", "q": "乙"},
    ).json()
    assert _ids(combined) == [3]

    assert client.get("/api/accounts/1/source-issues", params={"category": "bogus"}).status_code == 422
    assert client.get("/api/accounts/1/source-issues", params={"reason": "bogus"}).status_code == 422


def test_search_is_literal_and_matches_chinese_titles_and_usernames(client, admin):
    _seed_base(client)

    async def add():
        async with client.app.state.db.write() as session:
            session.add_all(
                [
                    Source(
                        id=30, account_id=1, channel_id=130, title="100%_off",
                        username="percent_user", enabled=True, last_error="NETWORK: x",
                    ),
                    Source(
                        id=31, account_id=1, channel_id=131, title="100Xoff",
                        username="percentXuser", enabled=True, last_error="NETWORK: x",
                    ),
                    Source(
                        id=32, account_id=1, channel_id=132, title="back\\slash",
                        enabled=True, last_error="NETWORK: x",
                    ),
                    Source(
                        id=33, account_id=1, channel_id=133, title="普通源",
                        username="中文用户", enabled=True, last_error="NETWORK: x",
                    ),
                ]
            )

    client.portal.call(add)

    def search(q):
        return _ids(
            client.get("/api/accounts/1/source-issues", params={"category": "all", "q": q}).json()
        )

    assert search("甲频") == [2]
    assert search("中文") == [33]
    # Wildcards and the escape character are literal user text.
    assert search("%") == [30]
    assert search("_") == [30]
    assert search("percent_") == [30]
    assert search("\\") == [32]
    assert search("100%") == [30]
    assert search(" 甲频 ") == [2]
    assert search("") == [1, 2, 3, 4, 5, 6, 9, 30, 31, 32, 33]
    assert search("不存在") == []

    long = client.get("/api/accounts/1/source-issues", params={"q": "x" * 101})
    assert long.status_code == 422


def test_folder_filter_is_account_scoped(client, admin):
    _seed_base(client)
    body = client.get(
        "/api/accounts/1/source-issues", params={"category": "all", "folder": 10}
    ).json()
    assert _ids(body) == [1, 2]
    assert body["total"] == 2
    assert body["folder"] == 10
    # Summary stays account-wide even when a folder narrows the page.
    assert body["summary"]["sources_total"] == 9
    assert body["summary"]["all"] == 7

    assert client.get("/api/accounts/1/source-issues", params={"folder": 20}).status_code == 404
    assert client.get("/api/accounts/1/source-issues", params={"folder": 999}).status_code == 404


def test_account_scope_and_same_name_across_accounts(client, admin):
    _seed_base(client)
    account1 = client.get("/api/accounts/1/source-issues", params={"category": "all"}).json()
    assert 20 not in _ids(account1)
    assert [row["id"] for row in account1["items"] if row["title"] == "同名频道"] == [1]

    account2 = client.get("/api/accounts/2/source-issues", params={"category": "all"}).json()
    assert _ids(account2) == [20]
    assert account2["items"][0]["title"] == "同名频道"
    assert account2["summary"]["sources_total"] == 1
    assert account2["summary"]["unreadable"] == 1

    assert client.get("/api/accounts/999/source-issues").status_code == 404


def test_requires_authentication_and_validates_limits(client, admin):
    _seed_base(client)
    assert client.get("/api/accounts/1/source-issues").status_code == 200
    assert client.get("/api/accounts/1/source-issues", params={"limit": 0}).status_code == 422
    assert client.get("/api/accounts/1/source-issues", params={"limit": 101}).status_code == 422
    assert client.get("/api/accounts/1/source-issues", params={"offset": -1}).status_code == 422
    assert client.get("/api/accounts/1/source-issues", params={"limit": 100}).status_code == 200

    client.cookies.clear()
    unauth = client.get("/api/accounts/1/source-issues")
    assert unauth.status_code == 401


def test_effective_rules_mirror_ingest_resolution(client, admin):
    _seed_base(client)

    async def add():
        async with client.app.state.db.write() as session:
            session.add_all(
                [
                    Destination(id=1, account_id=1, channel_id=501, title="目标一", username="dest_one"),
                    Destination(id=2, account_id=1, channel_id=502, title="目标二"),
                    Destination(id=3, account_id=1, channel_id=503, title="目标三"),
                    Destination(id=4, account_id=1, channel_id=504, title="目标四"),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    Route(id=1, account_id=1, folder_id=10, destination_id=1, enabled=True, mode="forward"),
                    Route(id=2, account_id=1, source_id=1, destination_id=1, enabled=True, mode="copy"),
                    Route(id=3, account_id=1, folder_id=10, destination_id=2, enabled=True, mode="forward"),
                    Route(id=4, account_id=1, source_id=1, destination_id=3, enabled=False, mode="forward"),
                    Route(id=5, account_id=1, folder_id=11, destination_id=3, enabled=True, mode="forward"),
                    Route(id=6, account_id=1, folder_id=10, destination_id=4, enabled=True, mode="forward"),
                    Route(id=7, account_id=1, folder_id=10, destination_id=4, enabled=True, mode="forward"),
                    # Source 1 also sits in folder 11 so the disabled direct route
                    # 4 must not hide folder route 5 for the same destination.
                    FolderSource(folder_id=11, source_id=1),
                ]
            )

    client.portal.call(add)
    body = client.get(
        "/api/accounts/1/source-issues", params={"category": "all", "folder": 10}
    ).json()
    rows = {row["id"]: row for row in body["items"]}

    # Source 1: direct route 2 overrides folder route 1 for dest 1; the disabled
    # direct route 4 does not hide folder route 5 for dest 3; two folder routes
    # for dest 4 keep the lower id; all four effective rules are returned (071:
    # the workbench no longer truncates at three).
    row1 = rows[1]
    assert row1["rule_count"] == 4
    assert row1["rules_truncated"] is False
    assert [rule["id"] for rule in row1["rules"]] == [2, 3, 5, 6]
    assert [rule["scope"] for rule in row1["rules"]] == ["source", "folder", "folder", "folder"]
    assert row1["rules"][0]["destination_title"] == "目标一"
    assert row1["rules"][0]["destination_username"] == "dest_one"
    assert row1["rules"][0]["folder_title"] is None
    assert row1["rules"][1]["folder_title"] == "分组甲"
    assert row1["rules"][0]["mode"] == "copy"

    # Source 2 has no direct route: all folder routes apply, none truncated.
    row2 = rows[2]
    assert row2["rule_count"] == 3
    assert row2["rules_truncated"] is False
    assert [rule["id"] for rule in row2["rules"]] == [1, 3, 6]


def test_read_state_and_timestamps(client, admin):
    _seed_base(client)
    body = client.get("/api/accounts/1/source-issues", params={"category": "all"}).json()
    rows = {row["id"]: row for row in body["items"]}

    assert rows[1]["read_state"] == "unreadable"
    assert rows[1]["lag"] == 0
    assert rows[1]["record_updated_at"] is not None
    assert rows[1]["last_synced_at"] is None

    assert rows[2]["read_state"] == "behind"
    assert rows[2]["lag"] == 50
    assert rows[2]["last_msg_id"] == 50 and rows[2]["head_msg_id"] == 100

    assert rows[4]["read_state"] == "unknown"
    assert rows[4]["last_synced_at"] is None

    assert rows[5]["read_state"] == "disabled"
    assert rows[6]["read_state"] == "disabled"

    assert rows[9]["read_state"] == "caught_up"
    assert rows[9]["lag"] == 0


def test_get_does_not_mutate_sources(client, admin):
    _seed_base(client)

    def snapshot():
        async def read():
            async with client.app.state.db.read() as session:
                rows = (
                    await session.execute(
                        select(
                            Source.id,
                            Source.enabled,
                            Source.unreadable,
                            Source.last_error,
                            Source.last_synced_at,
                            Source.updated_at,
                        ).order_by(Source.id)
                    )
                ).all()
                return [tuple(row) for row in rows]

        return client.portal.call(read)

    before = snapshot()
    assert client.get("/api/accounts/1/source-issues", params={"category": "all"}).status_code == 200
    assert client.get("/api/accounts/1/source-issues", params={"category": "all", "reason": "unreadable"}).status_code == 200
    assert snapshot() == before


def test_query_budget_constant_with_more_sources(client, admin):
    _seed_base(client)

    async def add_many():
        async with client.app.state.db.write() as session:
            session.add_all(
                [
                    Source(
                        id=100 + i, account_id=1, channel_id=1000 + i, title=f"批量源{i}",
                        enabled=True, last_error="NETWORK: reset", last_synced_at=now(),
                    )
                    for i in range(60)
                ]
            )

    client.portal.call(add_many)

    def count_selects(limit):
        statements: list[str] = []
        engine = client.app.state.db.engine.sync_engine

        def before_cursor_execute(conn, cursor, statement, parameters, context, executemany):
            statements.append(statement)

        event.listen(engine, "before_cursor_execute", before_cursor_execute)
        try:
            response = client.get(
                "/api/accounts/1/source-issues", params={"category": "all", "limit": limit}
            )
        finally:
            event.remove(engine, "before_cursor_execute", before_cursor_execute)
        assert response.status_code == 200, response.text
        selects = [
            s for s in statements
            if s.lstrip().upper().startswith("SELECT") and "sqlite_" not in s
        ]
        return selects, response.json()

    small_selects, small_body = count_selects(5)
    large_selects, large_body = count_selects(50)
    assert len(small_body["items"]) == 5
    assert len(large_body["items"]) == 50
    # Same number of queries whether the page has 5 or 50 rows: folders load in
    # one selectin query and rules in one account-wide route query.
    assert len(small_selects) == len(large_selects)
    assert len(large_selects) <= 8


def test_sql_reason_expression_matches_python_classifier(client, admin):
    _seed_base(client)
    cases = [
        ("FLOOD_WAIT: 需等待 30s", "rate_limit"),
        ("FLOOD: too many", "rate_limit"),
        ("SLOW_MODE: 慢速模式", "slow_mode"),
        ("CHANNEL_PRIVATE: 频道不可访问", "channel_unavailable"),
        ("CHANNEL_INVALID: invalid", "channel_unavailable"),
        ("CHAT_WRITE_FORBIDDEN: no", "permission"),
        ("CHAT_ADMIN_REQUIRED: need admin", "permission"),
        ("SESSION_REVOKED: revoked", "session"),
        ("SESSION_DUPLICATED: dup", "session"),
        ("NETWORK: reset", "network"),
        ("TIMEOUT: timeout", "network"),
        ("FILTERED: rule", "filtered"),
        ("PROTECTED: noforwards", "protected"),
        ("RPC_ERROR: boom", "catchup_failed"),
        ("未知错误", "catchup_failed"),
        ("AD: 广告", "catchup_failed"),
        ("需等待 10s", "rate_limit"),
        ("限流", "rate_limit"),
        ("已退出或被封", "channel_unavailable"),
        ("没有该频道的发帖权限", "permission"),
        ("需要管理员权限", "permission"),
        ("权限不足", "permission"),
        ("会话在另一台主机", "session"),
        ("重新登录", "session"),
        ("连接超时", "network"),
        ("禁止转发", "protected"),
    ]
    for error, kind in cases:
        assert source_issue(error)[0] == kind, error

    async def add_cases():
        async with client.app.state.db.write() as session:
            session.add_all(
                [
                    Source(
                        id=500 + i, account_id=1, channel_id=5000 + i, title=f"分类源{i}",
                        enabled=True, last_error=error, last_synced_at=now(),
                    )
                    for i, (error, _kind) in enumerate(cases)
                ]
            )
            session.add(
                Source(
                    id=600, account_id=1, channel_id=6000, title="不可读无错误",
                    enabled=True, unreadable=True,
                )
            )

    client.portal.call(add_cases)
    # Base seed rows that already carry an error classification.
    by_kind: dict[str, list[int]] = {
        "rate_limit": [3],
        "slow_mode": [6],
        "channel_unavailable": [2, 9],
        "network": [4],
    }
    for i, (_error, kind) in enumerate(cases):
        by_kind.setdefault(kind, []).append(500 + i)

    for kind, ids in by_kind.items():
        body = client.get(
            "/api/accounts/1/source-issues",
            params={"category": "all", "reason": kind, "limit": 100},
        ).json()
        assert sorted(_ids(body)) == sorted(ids), kind
        for row in body["items"]:
            assert row["error_code"] == kind, (row["id"], kind)
            assert "error" not in row

    unreadable = client.get(
        "/api/accounts/1/source-issues", params={"category": "all", "reason": "unreadable"}
    ).json()
    assert 600 in _ids(unreadable)
    assert 600 not in [row["id"] for row in unreadable["items"] if row["error_code"]]
