"""Prometheus text: the numbers an operator would page on, and the token gate."""
from __future__ import annotations

from datetime import timedelta
from types import SimpleNamespace

import pytest
from app.db.models import (
    D_FAILED,
    D_PENDING,
    D_SENT,
    Account,
    Delivery,
    Destination,
    Route,
    Source,
)
from app.main import create_app
from app.obs import metrics
from app.utils import now
from fastapi.testclient import TestClient
from sqlalchemy import select


class FakeRuntimes:
    def __init__(self, mapping):
        self.mapping = mapping

    def get(self, account_id):
        return self.mapping.get(account_id)


def _runtime(online=True, paused=False, flood=0):
    return SimpleNamespace(
        client=object() if online else None,
        paused=paused,
        throttled_for=lambda: flood,
    )


async def _seed(db):
    async with db.write() as session:
        session.add(Account(phone="+10000000002"))
        session.add(Destination(account_id=1, channel_id=777, title="目标频道"))
        session.add(Source(account_id=1, channel_id=555, title="源频道"))
        session.add(Source(account_id=1, channel_id=556, title="死源", unreadable=True))
        session.add(Source(account_id=1, channel_id=557, title="停用的源", enabled=False))
        session.add(Route(account_id=1, destination_id=1, mode="forward"))
    async with db.write() as session:
        for msg_id, state in ((1, D_PENDING), (2, D_PENDING), (3, D_SENT), (4, D_FAILED)):
            session.add(
                Delivery(
                    route_id=1,
                    source_id=1,
                    src_channel_id=555,
                    src_msg_id=msg_id,
                    dst_channel_id=777,
                    status=state,
                )
            )


async def test_the_exposition_carries_the_health_numbers(db):
    await _seed(db)
    runtimes = FakeRuntimes({1: _runtime(online=True, flood=12)})
    text = await metrics.render(db, runtimes)
    assert "tgcopy_up 1" in text
    assert 'tgcopy_account_online{account="1",name="+10000000002"} 1' in text
    assert 'tgcopy_account_flood_seconds{account="1",name="+10000000002"} 12' in text
    assert 'tgcopy_queue{status="pending"} 2' in text
    assert 'tgcopy_sources{state="unreadable"} 1' in text
    assert 'tgcopy_sources{state="disabled"} 1' in text
    assert "tgcopy_routes_enabled 1" in text
    # Every block has HELP/TYPE so a scraper never has to guess the type.
    assert "# TYPE tgcopy_up gauge" in text
    assert "# TYPE tgcopy_queue_oldest_seconds gauge" in text


async def test_an_offline_account_is_reported_as_zero(db):
    await _seed(db)
    text = await metrics.render(db, FakeRuntimes({1: _runtime(online=False, paused=True)}))
    assert 'tgcopy_account_online{account="1",name="+10000000002"} 0' in text
    assert 'tgcopy_account_paused{account="1",name="+10000000002"} 1' in text
    assert "tgcopy_accounts_online 0" in text


async def test_the_oldest_pending_delivery_has_an_age(db):
    await _seed(db)
    late = now() - timedelta(minutes=10)
    async with db.write() as session:
        for row in await session.scalars(select(Delivery).where(Delivery.status == D_PENDING)):
            row.next_attempt_at = late
            row.created_at = late

    text = await metrics.render(db, FakeRuntimes({}))

    line = next(row for row in text.splitlines() if row.startswith("tgcopy_queue_oldest_seconds "))
    assert float(line.split()[1]) == pytest.approx(600, abs=5)
    assert "tgcopy_queue_waiting 0" in text


async def test_a_delivery_waiting_for_its_recheck_is_not_late(db):
    await _seed(db)
    async with db.write() as session:
        row = await session.get(Delivery, 1)
        row.next_attempt_at = now() + timedelta(minutes=20)

    text = await metrics.render(db, FakeRuntimes({}))

    # A comment thread that is only due in twenty minutes is not a stuck queue: the
    # age stays at zero and the row shows up as waiting instead.
    line = next(row for row in text.splitlines() if row.startswith("tgcopy_queue_oldest_seconds "))
    assert float(line.split()[1]) == 0
    assert "tgcopy_queue_waiting 1" in text


def test_the_endpoint_is_invisible_without_a_configured_token(settings):
    application = create_app(settings)
    with TestClient(application) as client:
        assert client.get("/metrics").status_code == 404


def test_a_wrong_token_is_forbidden(settings):
    configured = settings.model_copy(update={"metrics_token": "s3cret"})
    application = create_app(configured)
    with TestClient(application) as client:
        assert client.get("/metrics").status_code == 403
        assert client.get("/metrics", headers={"Authorization": "Bearer nope"}).status_code == 403


def test_the_bearer_token_opens_the_endpoint(settings):
    configured = settings.model_copy(update={"metrics_token": "s3cret"})
    application = create_app(configured)
    with TestClient(application) as client:
        response = client.get("/metrics", headers={"Authorization": "Bearer s3cret"})
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/plain")
        assert "tgcopy_up 1" in response.text
        # The query string is the fallback for scrapers that cannot set headers.
        assert client.get("/metrics?token=s3cret").status_code == 200


async def test_the_exposition_reports_the_data_volume(db, settings):
    await _seed(db)
    runtimes = FakeRuntimes({})
    runtimes.settings = settings

    text = await metrics.render(db, runtimes)

    assert "# TYPE tgcopy_disk_volume_ratio gauge" in text
    assert "tgcopy_disk_volume_free_bytes " in text
    assert 'tgcopy_disk_project_bytes{kind="database"}' in text


async def test_a_switched_off_rule_does_not_age_the_queue(db):
    await _seed(db)
    async with db.write() as session:
        route = await session.get(Route, 1)
        route.enabled = False

    text = await metrics.render(db, FakeRuntimes({}))

    # Parked rows belong to a rule the operator paused on purpose: no page for them.
    assert 'tgcopy_queue{status="pending"} 0' in text
    line = next(row for row in text.splitlines() if row.startswith("tgcopy_queue_oldest_seconds "))
    assert float(line.split()[1]) == 0

