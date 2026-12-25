"""Iteration 071 A: source management list/detail and per-source deliveries.

Pins the new contract: account-wide distinct counts, unassigned SQL filter,
literal search, O(1) account-scoped detail with all effective rules classified
against the shared ingest resolver, and Source.id-scoped historical deliveries
that never fall back to account-wide rows or current-route inference.
"""
from __future__ import annotations

from app.db.models import (
    Account,
    Delivery,
    Destination,
    Folder,
    FolderSource,
    Route,
    Source,
)
from app.utils import now


def _seed(client):
    async def run():
        stamp = now()
        async with client.app.state.db.write() as session:
            session.add_all(
                [
                    Account(id=1, phone="+10000000011", status="online", paused=False),
                    Account(id=2, phone="+10000000012", status="online", paused=False),
                ]
            )
            session.add_all(
                [
                    Folder(id=10, account_id=1, folder_id=501, title="分组甲", emoticon="A"),
                    Folder(id=11, account_id=1, folder_id=502, title="分组乙"),
                    Folder(id=20, account_id=2, folder_id=601, title="别家分组"),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    Source(
                        id=1, account_id=1, channel_id=101, title="主频道", username="main",
                        enabled=True, is_member=True, can_read=True, last_synced_at=stamp,
                        last_msg_id=10, head_msg_id=20,
                    ),
                    Source(
                        id=2, account_id=1, channel_id=102, title="未分组健康", username="healthy",
                        enabled=True, is_member=False, can_read=True,
                    ),
                    Source(
                        id=3, account_id=1, channel_id=103, title="未分组失败", username=None,
                        enabled=True, is_member=True, last_error="CHANNEL_PRIVATE: 频道不可访问",
                        last_synced_at=stamp, last_msg_id=5, head_msg_id=5,
                    ),
                    Source(
                        id=4, account_id=1, channel_id=104, title="已停用", enabled=False, unreadable=True,
                    ),
                    Source(
                        id=5, account_id=1, channel_id=105, title="不可读", enabled=True,
                        unreadable=True, block_reason="This channel can't be displayed",
                    ),
                    Source(
                        id=6, account_id=1, channel_id=106, title="percent%_频道", enabled=True,
                        is_member=True, can_read=True,
                    ),
                    Source(
                        id=20, account_id=2, channel_id=101, title="主频道", username="other",
                        enabled=True, is_member=True, can_read=True, last_error="NETWORK: reset",
                    ),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    FolderSource(folder_id=10, source_id=1),
                    FolderSource(folder_id=11, source_id=1),
                    FolderSource(folder_id=10, source_id=4),
                    FolderSource(folder_id=10, source_id=5),
                    FolderSource(folder_id=20, source_id=20),
                ]
            )
            session.add_all(
                [
                    Destination(id=1, account_id=1, channel_id=501, title="目标一", username="dest_one"),
                    Destination(id=2, account_id=1, channel_id=502, title="目标二"),
                    Destination(id=3, account_id=1, channel_id=503, title="目标三"),
                    Destination(id=4, account_id=1, channel_id=504, title="目标四"),
                    Destination(id=5, account_id=1, channel_id=505, title="目标五"),
                    Destination(id=6, account_id=2, channel_id=601, title="别家目标"),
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
                    Route(id=8, account_id=1, source_id=1, destination_id=5, enabled=True, mode="forward"),
                    Route(id=9, account_id=1, source_id=1, destination_id=2, enabled=True, mode="forward"),
                    Route(id=10, account_id=1, source_id=2, destination_id=1, enabled=True, mode="forward"),
                    Route(id=12, account_id=2, source_id=20, destination_id=6, enabled=True, mode="forward"),
                ]
            )
            await session.flush()
            session.add_all(
                [
                    Delivery(id=1, route_id=2, source_id=1, src_channel_id=101, src_msg_id=1, dst_channel_id=501, status="sent"),
                    Delivery(id=2, route_id=2, source_id=1, src_channel_id=101, src_msg_id=2, dst_channel_id=501, status="failed", error="NETWORK: x"),
                    Delivery(id=3, route_id=9, source_id=1, src_channel_id=101, src_msg_id=3, dst_channel_id=502, status="failed", error="FLOOD_WAIT"),
                    Delivery(id=4, route_id=3, source_id=2, src_channel_id=102, src_msg_id=1, dst_channel_id=502, status="sent"),
                    # Legacy row without a source_id: same channel, account-wide history only.
                    Delivery(id=5, route_id=2, source_id=None, src_channel_id=101, src_msg_id=4, dst_channel_id=501, status="failed", error="NETWORK: legacy"),
                    Delivery(id=6, route_id=12, source_id=20, src_channel_id=101, src_msg_id=1, dst_channel_id=601, status="failed", error="NETWORK: other"),
                ]
            )

    client.portal.call(run)


def _ids(body):
    return [row["id"] for row in body["items"]]


def test_list_all_summary_unassigned_and_folder_views(client, admin):
    _seed(client)
    body = client.get("/api/accounts/1/sources", params={"sort": "id"}).json()
    assert body["schema_version"] == "tgcopy-source-list-1"
    assert body["view"] == "all" and body["folder"] is None
    assert body["total"] == 6 and body["has_more"] is False
    assert _ids(body) == [1, 2, 3, 4, 5, 6]
    assert body["summary"] == {
        "sources_total": 6,
        "unassigned": 3,
        "enabled": 5,
        "disabled": 1,
        "unreadable": 1,
        "read_error": 1,
        "not_joined": 1,
        "folders": 2,
    }
    assert [item["id"] for item in body["folders"]] == [10, 11]
    text = client.get("/api/accounts/1/sources", params={"sort": "id"}).text
    for needle in ("CHANNEL_PRIVATE", "This channel", "last_error", "block_reason"):
        assert needle not in text, needle
    row1 = body["items"][0]
    assert row1["rule_count"] == 5
    assert row1["rules_truncated"] is False
    assert [rule["id"] for rule in row1["rules"]] == [2, 8, 9, 5, 6]
    assert [rule["scope"] for rule in row1["rules"]] == ["source", "source", "source", "folder", "folder"]
    assert [folder["id"] for folder in row1["folders"]] == [10, 11]
    row3 = next(item for item in body["items"] if item["id"] == 3)
    assert row3["error_code"] == "channel_unavailable"
    assert row3["read_state"] == "caught_up" and row3["lag"] == 0
    row5 = next(item for item in body["items"] if item["id"] == 5)
    assert row5["block_code"] == "restricted" and row5["block_label"] == "频道受限（原因未分类）"
    assert row5["read_state"] == "unreadable"

    unassigned = client.get("/api/accounts/1/sources", params={"view": "unassigned", "sort": "id"}).json()
    assert unassigned["view"] == "unassigned"
    assert _ids(unassigned) == [2, 3, 6] and unassigned["total"] == 3
    assert unassigned["summary"]["unassigned"] == 3

    folder = client.get("/api/accounts/1/sources", params={"view": "folder", "folder": 10, "sort": "id"}).json()
    assert _ids(folder) == [1, 4, 5] and folder["total"] == 3
    assert folder["view"] == "folder" and folder["folder"] == 10
    # summary stays account-wide, not narrowed by the folder view.
    assert folder["summary"]["sources_total"] == 6


def test_filters_search_sort_pagination_and_scope_errors(client, admin):
    _seed(client)
    assert _ids(client.get("/api/accounts/1/sources", params={"status": "enabled", "sort": "id"}).json()) == [1, 2, 3, 5, 6]
    assert _ids(client.get("/api/accounts/1/sources", params={"status": "off", "sort": "id"}).json()) == [4]
    assert _ids(client.get("/api/accounts/1/sources", params={"status": "unreadable", "sort": "id"}).json()) == [5]
    assert _ids(client.get("/api/accounts/1/sources", params={"status": "read_error", "sort": "id"}).json()) == [3]
    assert _ids(client.get("/api/accounts/1/sources", params={"status": "not_joined", "sort": "id"}).json()) == [2]

    # Literal LIKE characters: % and _ must not act as wildcards.
    assert _ids(client.get("/api/accounts/1/sources", params={"q": "%", "sort": "id"}).json()) == [6]
    assert _ids(client.get("/api/accounts/1/sources", params={"q": "_", "sort": "id"}).json()) == [6]
    assert _ids(client.get("/api/accounts/1/sources", params={"q": "主频道"}).json()) == [1]
    assert _ids(client.get("/api/accounts/1/sources", params={"q": "1"}).json()) == [1]
    assert _ids(client.get("/api/accounts/1/sources", params={"q": "other"}).json()) == []

    lag = client.get("/api/accounts/1/sources", params={"sort": "lag"}).json()
    assert lag["items"][0]["id"] == 1 and lag["items"][0]["lag"] == 10

    page1 = client.get("/api/accounts/1/sources", params={"sort": "id", "limit": 2}).json()
    page2 = client.get("/api/accounts/1/sources", params={"sort": "id", "limit": 2, "offset": 2}).json()
    page4 = client.get("/api/accounts/1/sources", params={"sort": "id", "limit": 2, "offset": 4}).json()
    assert _ids(page1) == [1, 2] and page1["has_more"] is True and page1["total"] == 6
    assert _ids(page2) == [3, 4] and page2["has_more"] is True
    assert _ids(page4) == [5, 6] and page4["has_more"] is False

    assert client.get("/api/accounts/1/sources", params={"limit": 101}).status_code == 422
    assert client.get("/api/accounts/1/sources", params={"limit": 0}).status_code == 422
    assert client.get("/api/accounts/1/sources", params={"offset": -1}).status_code == 422
    assert client.get("/api/accounts/1/sources", params={"view": "folder"}).status_code == 422
    assert client.get("/api/accounts/1/sources", params={"view": "folder", "folder": 20}).status_code == 404
    assert client.get("/api/accounts/1/sources", params={"view": "folder", "folder": 999}).status_code == 404
    assert client.get("/api/accounts/999/sources").status_code == 404

    # The same channel id/title in another account stays independent.
    other = client.get("/api/accounts/2/sources", params={"sort": "id"}).json()
    assert _ids(other) == [20] and other["summary"]["sources_total"] == 1
    assert _ids(client.get("/api/accounts/2/sources", params={"q": "主频道"}).json()) == [20]

    client.cookies.clear()
    assert client.get("/api/accounts/1/sources").status_code == 401


def test_detail_classifies_configured_rules_and_counts_own_deliveries(client, admin):
    _seed(client)
    response = client.get("/api/accounts/1/sources/1")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["schema_version"] == "tgcopy-source-detail-1"
    assert body["item"]["id"] == 1
    assert body["effective_rule_count"] == 5
    assert body["overridden_rule_count"] == 3
    assert body["disabled_rule_count"] == 1

    rules = {rule["id"]: rule for rule in body["configured_rules"]}
    assert set(rules) == {1, 2, 3, 4, 5, 6, 7, 8, 9}
    assert rules[2]["status"] == "effective"
    assert rules[5]["status"] == "effective"
    assert rules[8]["status"] == "effective" and rules[9]["status"] == "effective"
    assert rules[1]["status"] == "overridden" and rules[1]["winner_rule_id"] == 2
    assert rules[1]["reason"] == "overridden_by_source_route"
    assert rules[3]["status"] == "overridden" and rules[3]["winner_rule_id"] == 9
    assert rules[4]["status"] == "disabled" and rules[4]["enabled"] is False
    assert rules[7]["status"] == "overridden" and rules[7]["winner_rule_id"] == 6

    # Only rows attributed to Source.id=1 in account 1: the NULL legacy row and
    # the other account's row are excluded.
    assert body["delivery_counts"] == {"total": 3, "sent": 1, "failed": 2, "pending": 0, "skipped": 0}
    assert "CHANNEL_PRIVATE" not in response.text

    assert client.get("/api/accounts/2/sources/1").status_code == 404
    assert client.get("/api/accounts/1/sources/20").status_code == 404
    assert client.get("/api/accounts/1/sources/999").status_code == 404
    assert client.get("/api/accounts/999/sources/1").status_code == 404


def test_deliveries_source_filter_is_historical_and_account_scoped(client, admin):
    _seed(client)
    body = client.get("/api/deliveries", params={"account_id": 1, "source_id": 1}).json()
    assert [item["id"] for item in body["items"]] == [3, 2, 1]
    assert body["total"] == 3 and body["has_more"] is False

    # The legacy row with source_id NULL stays in account history, not here.
    account_failed = client.get(
        "/api/deliveries", params={"account_id": 1, "status_filter": "failed"}
    ).json()
    assert 5 in [item["id"] for item in account_failed["items"]]

    source2 = client.get("/api/deliveries", params={"account_id": 1, "source_id": 2}).json()
    assert [item["id"] for item in source2["items"]] == [4]

    stacked = client.get(
        "/api/deliveries", params={"account_id": 1, "source_id": 1, "route_id": 2}
    ).json()
    assert [item["id"] for item in stacked["items"]] == [2, 1]

    failed = client.get(
        "/api/deliveries", params={"account_id": 1, "source_id": 1, "status_filter": "failed"}
    ).json()
    assert [item["id"] for item in failed["items"]] == [3, 2]

    assert client.get("/api/deliveries", params={"account_id": 2, "source_id": 1}).status_code == 404
    assert client.get("/api/deliveries", params={"account_id": 1, "source_id": 20}).status_code == 404
    assert client.get("/api/deliveries", params={"account_id": 1, "source_id": 999}).status_code == 404

    other = client.get("/api/deliveries", params={"account_id": 2, "source_id": 20}).json()
    assert [item["id"] for item in other["items"]] == [6]

    csv_response = client.get("/api/deliveries.csv", params={"account_id": 1, "source_id": 1})
    assert csv_response.status_code == 200
    lines = [line for line in csv_response.text.splitlines() if line.strip()]
    assert len(lines) == 4  # header + the three attributed rows
    assert client.get("/api/deliveries.csv", params={"account_id": 2, "source_id": 1}).status_code == 404
