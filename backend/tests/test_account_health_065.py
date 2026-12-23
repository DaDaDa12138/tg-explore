"""Account health is a stable, non-sensitive summary over persisted state."""
from __future__ import annotations

from datetime import timedelta

from app.db.models import (
    Account,
    Delivery,
    Destination,
    Route,
    Source,
)
from app.utils import now


def _setup(client):
    response = client.post("/api/auth/setup", json={"username": "admin", "password": "supersecret123"})
    assert response.status_code == 200, response.text
    return client.cookies.get("tgc_csrf")


def _seed(client):
    async def run():
        stamp = now()
        async with client.app.state.db.write() as session:
            session.add(Account(id=1, phone="+10000000001", status="online", paused=False))
            session.add(
                Source(
                    id=1,
                    account_id=1,
                    channel_id=111,
                    title="private-source-title",
                    baselined=True,
                    unreadable=True,
                    last_error="CHANNEL_PRIVATE: 频道不可访问",
                )
            )
            session.add(Destination(id=1, account_id=1, channel_id=500, title="dest", can_post=True))
            session.add(
                Route(
                    id=1,
                    account_id=1,
                    source_id=1,
                    destination_id=1,
                    mode="forward",
                    enabled=True,
                )
            )
            await session.flush()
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
                        attempts=1,
                        error="FLOOD_WAIT: 需等待 5s",
                        next_attempt_at=stamp + timedelta(seconds=5),
                        updated_at=stamp,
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
                        updated_at=stamp,
                    ),
                    Delivery(
                        id=3,
                        route_id=1,
                        source_id=1,
                        src_channel_id=111,
                        src_msg_id=1003,
                        dst_channel_id=500,
                        status="sent",
                        attempts=1,
                        sent_at=stamp,
                    ),
                ]
            )

    client.portal.call(run)


def test_account_health_explains_limits_without_raw_errors(client):
    _setup(client)
    _seed(client)

    body = client.get("/api/accounts").json()
    assert len(body) == 1
    health = body[0]["health"]
    # A current retry outranks the historical failed row; the failed stock is
    # reported on the separate history axis instead of degrading current state.
    assert health["state"] == "retrying"
    assert health["delivery"]["pending"] == 1
    assert health["delivery"]["retrying"] == 1
    assert health["delivery"]["failed"] == 1
    assert health["delivery"]["exhausted"] == 1
    assert health["delivery"]["cooldown"] == 1
    assert health["delivery"]["next_retry_state"] == "cooldown"
    assert health["delivery"]["next_retry_at"] is not None
    assert health["history"]["failed"] == 1
    assert health["history"]["actionable"] == 1
    assert health["delivery"]["recent_successes"][0]["delivery_id"] == 3
    assert health["flood"]["active"] is None
    assert health["flood"]["last_observed_seconds"] == 5
    assert health["flood"]["label"] == "当前限流状态未知"
    assert health["catchup"]["code"] == "channel_unavailable"
    assert health["catchup"]["unreadable_sources"] == 1
    assert health["recent"][0]["delivery_id"] == 1
    assert health["recent"][0]["category"] == "retry_cooldown"
    assert health["recent"][1]["delivery_id"] == 2
    assert health["recent"][1]["category"] == "failed_exhausted"
    rendered = str(health)
    assert "upstream detail" not in rendered
    assert "private-source-title" not in rendered
    assert "111" not in rendered
    assert "FLOOD_WAIT" not in str(body)
    assert "CHANNEL_PRIVATE" not in str(body)


def test_account_health_reports_pause_and_current_cooldown(client):
    _setup(client)
    _seed(client)

    async def run():
        async with client.app.state.db.write() as session:
            account = await session.get(Account, 1)
            account.paused = True
            account.flood_until = now() + timedelta(seconds=30)

    client.portal.call(run)
    health = client.get("/api/accounts").json()[0]["health"]
    assert health["state"] == "paused"
    assert health["flood"]["active"] is True
    assert health["flood"]["source"] == "database"
    assert health["flood"]["remaining_seconds"] > 0
    assert health["flood"]["label"] == "当前限流冷却中"


def test_delivery_deep_link_is_scoped_and_requires_auth(client):
    assert client.get("/api/deliveries/1").status_code == 401
    _setup(client)
    _seed(client)
    assert client.get("/api/deliveries/1", params={"account_id": 1}).status_code == 200
    assert client.get("/api/deliveries/1", params={"account_id": 2}).status_code == 403
    assert client.get("/api/deliveries/999", params={"account_id": 1}).status_code == 404


def test_source_issue_accepts_persisted_human_messages_without_codes():
    from app.telegram.health import source_issue

    assert source_issue("频道不可访问（已退出或被封）") == (
        "channel_unavailable",
        "频道不可访问",
    )
    assert source_issue("需要管理员权限") == ("permission", "发帖权限不足")
    assert source_issue("登录状态已失效，请重新登录") == ("session", "登录状态失效")
    assert source_issue("Telegram 限流，需等待 5s")[0] == "rate_limit"
    assert source_issue("unexpected text") == ("catchup_failed", "读取失败")
