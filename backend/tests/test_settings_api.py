"""HTTP surface of the runtime settings endpoints (proxy config + tuning)."""
from __future__ import annotations

from app.api import routes_settings


def test_settings_require_authentication(client):
    assert client.get("/api/settings").status_code == 401


def test_settings_summary_reports_transfer_limits(client, admin):
    response = client.get("/api/settings")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["transfer"]["upload_streams"] >= 1
    assert body["transfer"]["download_gate"] >= 1
    assert body["proxy"]["mode"] == "none"
    assert "password" not in body["proxy"]
    assert body["api"]["public_api"] is False


def test_proxy_validation_rejects_broken_config(client, admin):
    response = client.put(
        "/api/settings/proxy",
        json={"mode": "socks5", "host": "", "port": 0},
        headers={"x-csrf-token": admin},
    )
    assert response.status_code == 400, response.text
    assert "请填写代理主机地址" in response.json()["detail"]


def test_proxy_test_rejects_broken_config_before_connecting(client, admin):
    response = client.post(
        "/api/settings/proxy/test",
        json={"mode": "mtproxy", "host": "proxy.local", "port": 443},
        headers={"x-csrf-token": admin},
    )
    assert response.status_code == 400, response.text
    assert "secret" in response.json()["detail"]


def test_a_dead_proxy_is_rejected_and_the_old_config_survives(client, admin, monkeypatch):
    async def fake_probe(settings, proxy):
        return {
            "ok": False,
            "code": "NETWORK",
            "error": "无法通过该代理连接 Telegram：连接超时",
            "latency_ms": None,
            "dc": None,
        }

    monkeypatch.setattr(routes_settings, "_probe", fake_probe)
    response = client.put(
        "/api/settings/proxy",
        json={"mode": "socks5", "host": "10.9.9.9", "port": 1080},
        headers={"x-csrf-token": admin},
    )
    assert response.status_code == 400, response.text
    assert "代理" in response.json()["detail"]
    assert client.get("/api/settings").json()["proxy"]["mode"] == "none"


def test_a_working_proxy_is_stored_without_leaking_the_password(client, admin, monkeypatch):
    async def fake_probe(settings, proxy):
        return {"ok": True, "latency_ms": 42, "dc": 2, "nearest_dc": 2, "country": "US", "error": None}

    monkeypatch.setattr(routes_settings, "_probe", fake_probe)
    response = client.put(
        "/api/settings/proxy",
        json={"mode": "socks5", "host": "10.9.9.9", "port": 1080, "username": "u", "password": "p"},
        headers={"x-csrf-token": admin},
    )
    assert response.status_code == 200, response.text
    assert response.json()["proxy"]["password_set"] is True
    saved = client.get("/api/settings").json()["proxy"]
    assert saved["mode"] == "socks5" and saved["host"] == "10.9.9.9"
    assert "password" not in saved
