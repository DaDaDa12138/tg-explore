"""The API contract the frontend relies on: unambiguous timestamps, typed errors.

The UI used to patch up naive timestamps by appending a Z in lib/format.ts.
That only worked while every value happened to be naive UTC, so the serialisers
are pinned here: anything ISO-shaped in a response must carry an explicit offset.
"""
from __future__ import annotations

import re

import pytest
from app.db.models import D_PENDING, Delivery
from app.utils import now

# Matches a bare date-time, with or without fractional seconds and offset.
ISO = re.compile(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(Z|[+-]\d{2}:\d{2})?$")

ENDPOINTS = [
    "/api/auth/state",
    "/api/auth/me",
    "/api/auth/totp",
    "/api/stats",
    "/api/accounts",
    "/api/routes?account_id=1",
    "/api/destinations?account_id=1",
    "/api/folders?account_id=1",
    "/api/sources?account_id=1",
    "/api/system/info",
    "/api/runtime-summary",
    "/api/system/backups",
    "/api/deliveries",
    "/api/deliveries/reasons",
    "/api/logs?limit=50",
    "/api/rss/feeds",
    "/api/settings",
    "/api/traffic?days=7",
    "/api/debug/tasks",
    "/api/debug/catchup",
    "/api/library/roots",
    "/api/library/watch-roots",
    "/api/library/libraries",
    "/api/library/dav",
]


def _walk(node, path="body"):
    """Yield (path, value) for every string that looks like a timestamp."""
    if isinstance(node, dict):
        for key, value in node.items():
            yield from _walk(value, f"{path}.{key}")
    elif isinstance(node, list):
        for index, value in enumerate(node):
            yield from _walk(value, f"{path}[{index}]")
    elif isinstance(node, str) and ISO.match(node):
        yield path, node


@pytest.mark.parametrize("endpoint", ENDPOINTS)
def test_every_timestamp_carries_an_offset(client, admin, endpoint):
    response = client.get(endpoint)
    assert response.status_code == 200, f"{endpoint}: {response.status_code} {response.text[:200]}"
    naive = [f"{path}={value}" for path, value in _walk(response.json()) if not value.endswith("Z")]
    assert not naive, f"{endpoint} returned timestamps without a UTC offset: {naive[:5]}"


def test_delivery_serialiser_marks_utc():
    from app.api.routes_stats import _serialise_delivery

    stamp = now()
    row = Delivery(
        route_id=1,
        src_channel_id=10,
        src_msg_id=20,
        dst_channel_id=30,
        status=D_PENDING,
        next_attempt_at=stamp,
        sent_at=stamp,
        received_at=stamp,
        first_claim_at=stamp,
        started_at=stamp,
    )
    payload = _serialise_delivery(row, {}, {})
    for field in ("next_attempt_at", "sent_at", "received_at", "first_claim_at", "started_at"):
        assert payload[field].endswith("Z"), f"{field}={payload[field]}"
    assert payload["id"] is None  # nothing was persisted


def test_rss_feed_timestamps_are_explicit():
    from app.api.rss.common import _iso

    assert _iso(now()).endswith("Z")
    assert _iso(None) is None


def test_unauthenticated_error_is_machine_readable(client):
    response = client.get("/api/stats")
    assert response.status_code == 401
    detail = response.json()["detail"]
    assert detail["code"] == "NOT_AUTHENTICATED"
    # The UI renders this string verbatim, so it has to be Chinese and specific.
    assert detail["message"] == "登录已过期，请重新登录"


async def test_listed_rows_serialise_timestamps_with_z(client, admin, db):
    """The list endpoints format datetimes themselves; seed a row and check them."""
    from app.db.models import D_SENT, Account, Destination, Route

    stamp = now()
    async with db.write() as session:
        # Flush each parent: there are no ORM relationships here, so SQLAlchemy
        # cannot order the inserts by itself.
        session.add(Account(id=1, phone="+10000000001", status="online"))
        await session.flush()
        session.add(Destination(id=1, account_id=1, channel_id=222, title="目标频道"))
        await session.flush()
        session.add(Route(id=1, account_id=1, destination_id=1, mode="forward"))
        await session.flush()
        session.add(
            Delivery(
                route_id=1,
                src_channel_id=111,
                src_msg_id=5,
                dst_channel_id=222,
                status=D_SENT,
                received_at=stamp,
                first_claim_at=stamp,
                started_at=stamp,
                sent_at=stamp,
            )
        )

    for endpoint in ("/api/deliveries", "/api/routes?account_id=1", "/api/destinations?account_id=1", "/api/stats"):
        response = client.get(endpoint)
        assert response.status_code == 200, f"{endpoint}: {response.text[:200]}"
        naive = [f"{path}={value}" for path, value in _walk(response.json()) if not value.endswith("Z")]
        assert not naive, f"{endpoint} returned timestamps without a UTC offset: {naive[:5]}"

