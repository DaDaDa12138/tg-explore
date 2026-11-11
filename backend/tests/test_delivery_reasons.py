"""Delivery reasons digest and the per-row retry/skip actions."""
from __future__ import annotations

from app.db.models import Account, Delivery, Destination, Route, Source
from app.utils import now
from sqlalchemy import create_engine
from sqlalchemy.orm import Session


def _session(settings) -> Session:
    engine = create_engine(f"sqlite:///{settings.db_file}")
    return Session(engine)


def _seed(settings, rows: list[tuple[int, str, str | None]]) -> None:
    """rows = [(src_msg_id, status, error)] on one route."""
    with _session(settings) as session:
        session.add(Account(id=1, phone="+100", status="online"))
        session.flush()
        session.add(Source(id=1, account_id=1, channel_id=111, title="源频道", baselined=True))
        session.add(Destination(id=1, account_id=1, channel_id=222, access_hash=999, title="目标频道", can_post=True))
        session.flush()
        session.add(Route(id=1, account_id=1, source_id=1, destination_id=1, mode="forward", enabled=True))
        session.flush()
        for msg_id, status_value, error in rows:
            session.add(
                Delivery(
                    route_id=1,
                    source_id=1,
                    src_channel_id=111,
                    src_msg_id=msg_id,
                    strategy="forward",
                    status=status_value,
                    origin="live",
                    attempts=3,
                    next_attempt_at=now(),
                    dst_channel_id=222,
                    error=error,
                    received_at=now(),
                    sent_at=now() if status_value == "sent" else None,
                )
            )
        session.commit()


def test_reasons_are_counted_by_their_leading_code(client, settings, admin):
    _seed(
        settings,
        [
            (1, "skipped", "PROTECTED: 目标频道禁止转发"),
            (2, "skipped", "PROTECTED: 目标频道禁止转发"),
            (3, "skipped", "FILTERED: 视频短边 540px 低于 1080px"),
            (4, "skipped", "FILTERED: 视频短边 720px 低于 1080px"),
            (5, "skipped", "source post and comments no longer exist"),
            (6, "failed", "NETWORK: connection reset"),
        ],
    )
    response = client.get("/api/deliveries/reasons")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["total"] == 6
    counts = {(item["status"], item["code"]): item["count"] for item in body["items"]}
    assert counts[("skipped", "PROTECTED")] == 2
    assert counts[("skipped", "FILTERED")] == 2, "pixel detail must not split the bucket"
    assert counts[("skipped", "source post and comments no longer exist")] == 1
    assert counts[("failed", "NETWORK")] == 1
    top = body["items"][0]
    assert top["count"] == 2 and top["routes"] == 1 and top["sample"]


def test_the_reason_filter_narrows_the_list(client, settings, admin):
    _seed(
        settings,
        [
            (1, "skipped", "PROTECTED: 目标频道禁止转发"),
            (2, "skipped", "FILTERED: 视频短边 540px 低于 1080px"),
        ],
    )
    response = client.get("/api/deliveries", params={"reason": "FILTERED"})
    assert response.status_code == 200, response.text
    items = response.json()["items"]
    assert [item["src_msg_id"] for item in items] == [2]


def test_retry_one_row_puts_it_back_in_the_queue(client, settings, admin):
    _seed(settings, [(1, "failed", "NETWORK: connection reset")])
    response = client.post("/api/deliveries/1/retry", headers={"x-csrf-token": admin})
    assert response.status_code == 200, response.text
    assert response.json()["status"] == "pending"
    with _session(settings) as session:
        row = session.get(Delivery, 1)
        assert row.status == "pending"
        assert row.attempts == 0
        assert row.error is None


def test_a_sent_row_cannot_be_retried(client, settings, admin):
    _seed(settings, [(1, "sent", None)])
    response = client.post("/api/deliveries/1/retry", headers={"x-csrf-token": admin})
    assert response.status_code == 409


def test_skip_one_row_stops_it_retrying(client, settings, admin):
    _seed(settings, [(1, "failed", "NETWORK: connection reset")])
    response = client.post("/api/deliveries/1/skip", headers={"x-csrf-token": admin})
    assert response.status_code == 200, response.text
    with _session(settings) as session:
        row = session.get(Delivery, 1)
        assert row.status == "skipped"
        assert row.error.startswith("SKIPPED")


def test_skip_refuses_a_row_that_is_already_out(client, settings, admin):
    _seed(settings, [(1, "sent", None)])
    response = client.post("/api/deliveries/1/skip", headers={"x-csrf-token": admin})
    assert response.status_code == 409
