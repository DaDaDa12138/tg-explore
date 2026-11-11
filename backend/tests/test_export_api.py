"""CSV export and the destination "send a test message" button."""
from __future__ import annotations

from types import SimpleNamespace

from app.db.models import Account, Delivery, Destination, Route, Source
from app.utils import now
from sqlalchemy import create_engine, select
from sqlalchemy.orm import Session
from telethon import errors


def _session(settings) -> Session:
    """Seeding goes through the ORM so column defaults apply."""
    engine = create_engine(f"sqlite:///{settings.db_file}")
    return Session(engine)


def _seed(settings) -> None:
    with _session(settings) as session:
        session.add(Account(id=1, phone="+100", status="online"))
        session.flush()
        session.add(Source(id=1, account_id=1, channel_id=111, title="源频道", baselined=True))
        session.add(
            Destination(id=1, account_id=1, channel_id=222, access_hash=999, title="目标频道", can_post=True)
        )
        session.flush()
        session.add(Route(id=1, account_id=1, source_id=1, destination_id=1, mode="forward", enabled=True))
        session.flush()
        session.add(
            Delivery(
                route_id=1,
                source_id=1,
                src_channel_id=111,
                src_msg_id=10,
                strategy="reupload",
                status="sent",
                origin="live",
                attempts=1,
                dst_channel_id=222,
                received_at=now(),
                sent_at=now(),
            )
        )
        session.commit()


def _last_error(settings) -> str | None:
    with _session(settings) as session:
        return session.scalar(select(Destination.last_error))


def test_csv_export_uses_channel_names_and_a_bom(client, settings, admin):
    _seed(settings)
    response = client.get("/api/deliveries.csv")
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/csv")
    assert "attachment" in response.headers["content-disposition"]
    body = response.content.decode("utf-8")
    assert body.startswith("\ufeff")
    lines = body.lstrip("\ufeff").splitlines()
    assert lines[0].split(",") == ["时间", "来源频道", "目标频道", "状态", "方式", "触发", "尝试次数", "耗时(秒)", "错误"]
    assert "源频道" in lines[1] and "目标频道" in lines[1]
    assert "已发送" in lines[1] and "重传" in lines[1]


def test_csv_export_honours_the_status_filter(client, settings, admin):
    _seed(settings)
    response = client.get("/api/deliveries.csv", params={"status_filter": "failed"})
    assert response.status_code == 200
    assert len(response.content.decode("utf-8").lstrip("\ufeff").splitlines()) == 1


def test_destinations_report_rule_and_delivery_counts(client, settings, admin):
    _seed(settings)
    items = client.get("/api/destinations", params={"account_id": 1}).json()
    assert len(items) == 1
    assert items[0]["stats"]["routes"] == 1
    assert items[0]["stats"]["sent_24h"] == 1
    assert items[0]["stats"]["last_sent_at"] is not None


class _FakeClient:
    def __init__(self, error: Exception | None = None):
        self.error = error
        self.sent: list[tuple] = []

    async def send_message(self, peer, text):
        if self.error:
            raise self.error
        self.sent.append((peer, text))
        return SimpleNamespace(id=42)


class _FakeLimiter:
    async def acquire(self, channel_id):  # pragma: no cover - trivial
        return None


def _install(client, monkeypatch, fake_client):
    runtime = SimpleNamespace(client=fake_client, limiter=_FakeLimiter())
    monkeypatch.setattr(client.app.state.runtimes, "get", lambda account_id: runtime)


def test_test_message_returns_the_message_id(client, settings, admin, monkeypatch):
    _seed(settings)
    fake = _FakeClient()
    _install(client, monkeypatch, fake)
    response = client.post("/api/destinations/1/test", headers={"x-csrf-token": admin})
    assert response.status_code == 200, response.text
    assert response.json() == {"ok": True, "message_id": 42}
    assert "测试消息" in fake.sent[0][1]


def test_test_message_surfaces_a_permission_error(client, settings, admin, monkeypatch):
    _seed(settings)
    _install(client, monkeypatch, _FakeClient(errors.ChatWriteForbiddenError(request=None)))
    response = client.post("/api/destinations/1/test", headers={"x-csrf-token": admin})
    assert response.status_code == 400
    assert "发送失败" in response.json()["detail"]
    assert "CHAT_WRITE_FORBIDDEN" in (_last_error(settings) or "")


def test_test_message_requires_a_connected_account(client, settings, admin, monkeypatch):
    _seed(settings)
    monkeypatch.setattr(client.app.state.runtimes, "get", lambda account_id: None)
    response = client.post("/api/destinations/1/test", headers={"x-csrf-token": admin})
    assert response.status_code == 409
