from __future__ import annotations

import pytest
from starlette.websockets import WebSocketDisconnect


def _setup(client):
    response = client.post("/api/auth/setup", json={"username": "admin", "password": "supersecret123"})
    assert response.status_code == 200, response.text
    return client.cookies.get("tgc_csrf")


def test_health(client):
    body = client.get("/healthz").json()
    assert body["ok"] is True
    assert body["version"]


def test_setup_only_once(client):
    token = _setup(client)
    again = client.post(
        "/api/auth/setup",
        json={"username": "admin", "password": "anotherpass123"},
        headers={"x-csrf-token": token},
    )
    assert again.status_code in (400, 409)


def test_login_flow(client):
    token = _setup(client)
    client.post("/api/auth/logout", headers={"x-csrf-token": token})
    assert client.get("/api/auth/state").json()["authenticated"] is False

    bad = client.post("/api/auth/login", json={"username": "admin", "password": "wrongpass"})
    assert bad.status_code == 401

    good = client.post("/api/auth/login", json={"username": "admin", "password": "supersecret123"})
    assert good.status_code == 200
    assert client.get("/api/auth/me").json()["username"] == "admin"


def test_csrf_enforced_for_mutations(client):
    _setup(client)
    without = client.post("/api/deliveries/retry", json={})
    assert without.status_code == 403

    with_token = client.post(
        "/api/deliveries/retry", json={}, headers={"x-csrf-token": client.cookies.get("tgc_csrf")}
    )
    assert with_token.status_code == 200


def test_missing_csrf_cookie_is_reissued(client):
    _setup(client)
    client.cookies.delete("tgc_csrf")
    assert client.cookies.get("tgc_csrf") is None

    # A signed-in browser whose readable token got wiped must be able to recover
    # without logging out, otherwise every write answers 403 forever.
    response = client.get("/api/auth/me")
    assert response.status_code == 200
    token = client.cookies.get("tgc_csrf")
    assert token

    retry = client.post("/api/deliveries/retry", json={}, headers={"x-csrf-token": token})
    assert retry.status_code == 200


def test_empty_collections(client):
    _setup(client)
    assert client.get("/api/accounts").json() == []
    assert client.get("/api/folders", params={"account_id": 1}).json() == []
    assert client.get("/api/destinations", params={"account_id": 1}).json() == []
    assert client.get("/api/routes", params={"account_id": 1}).json() == []


def test_stats_shape(client):
    _setup(client)
    body = client.get("/api/stats").json()
    assert set(body["queue"]) == {"pending", "sending", "sent", "failed", "skipped"}
    assert body["sources"] == 0
    assert body["recent"] == []


def test_account_endpoints_require_login(client):
    assert client.get("/api/accounts").status_code == 401


def test_spa_shell_is_never_cached(client):
    response = client.get("/")
    if response.status_code == 503:
        return  # frontend bundle not built in this checkout
    assert response.status_code == 200
    # A cached shell keeps pointing at hashed bundles that vanish on redeploy.
    assert "no-store" in response.headers["cache-control"]


def test_api_responses_are_not_given_asset_caching(client):
    response = client.get("/healthz")
    assert "immutable" not in response.headers.get("cache-control", "")


def test_events_socket_pushes_bus_events(client):
    _setup(client)
    with client.websocket_connect("/ws/events") as socket:
        client.app.state.bus.publish({"type": "queued", "source": "test", "created": 2})
        for _ in range(20):
            event = socket.receive_json()
            if event.get("type") == "queued":
                assert event["created"] == 2
                break
        else:  # pragma: no cover - the socket never delivered our event
            raise AssertionError("the websocket never delivered the published event")


def test_events_socket_since_skips_replayed_history(client):
    _setup(client)
    bus = client.app.state.bus
    bus.publish({"type": "history"})
    cutoff = bus.recent()[-1]["seq"]
    with client.websocket_connect("/ws/events?since=" + str(cutoff)) as socket:
        bus.publish({"type": "live"})
        event = socket.receive_json()
        assert event["type"] == "live"
        assert event["seq"] > cutoff


def test_events_socket_requires_a_session(client):
    with pytest.raises(WebSocketDisconnect):
        with client.websocket_connect("/ws/events") as socket:
            socket.receive_json()

def test_login_locks_out_after_repeated_failures(client):
    _setup(client)
    csrf = {"x-csrf-token": client.cookies.get("tgc_csrf")}
    for attempt in range(4):
        bad = client.post("/api/auth/login", json={"username": "admin", "password": "wrongpass"}, headers=csrf)
        assert bad.status_code == 401, bad.text
        assert bad.json()["detail"]["code"] == "LOGIN_INVALID"
        assert bad.json()["detail"]["remaining"] == 4 - attempt
    locked = client.post("/api/auth/login", json={"username": "admin", "password": "wrongpass"}, headers=csrf)
    assert locked.status_code == 429, locked.text
    assert locked.json()["detail"]["code"] == "LOGIN_THROTTLED"
    assert int(locked.headers["retry-after"]) >= 1
    # even the right password waits out the lockout
    good = client.post("/api/auth/login", json={"username": "admin", "password": "supersecret123"}, headers=csrf)
    assert good.status_code == 429, good.text
