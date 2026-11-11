"""Two-factor login: RFC 6238 vectors plus the setup/enable/login flow."""
from __future__ import annotations

import base64

from app.security import totp

# RFC 6238 appendix B uses the ASCII secret "12345678901234567890".
RFC_SECRET = base64.b32encode(b"12345678901234567890").decode()


def test_codes_match_the_rfc6238_vectors():
    assert totp.code_at(RFC_SECRET, at=59) == "287082"
    assert totp.code_at(RFC_SECRET, at=1111111109) == "081804"
    assert totp.code_at(RFC_SECRET, at=1234567890) == "005924"


def test_verify_tolerates_one_step_of_drift():
    code = totp.code_at(RFC_SECRET, at=59)
    assert totp.verify(RFC_SECRET, code, at=59)
    assert totp.verify(RFC_SECRET, code, at=59 + 30)
    assert not totp.verify(RFC_SECRET, code, at=59 + 90)


def test_verify_rejects_garbage():
    assert not totp.verify(RFC_SECRET, "", at=59)
    assert not totp.verify(RFC_SECRET, "abcdef", at=59)
    assert not totp.verify(RFC_SECRET, "2870821", at=59)


def test_provisioning_uri_is_scannable():
    uri = totp.provisioning_uri("ABCDEF", "admin", "tg-copy")
    assert uri.startswith("otpauth://totp/tg-copy%3Aadmin?")
    assert "secret=ABCDEF" in uri and "digits=6" in uri and "period=30" in uri


def _enable(client, csrf):
    setup = client.post("/api/auth/totp/setup", headers={"x-csrf-token": csrf})
    assert setup.status_code == 200, setup.text
    body = setup.json()
    assert len(body["recovery_codes"]) == 8
    code = totp.code_at(body["secret"])
    enabled = client.post("/api/auth/totp/enable", json={"code": code}, headers={"x-csrf-token": csrf})
    assert enabled.status_code == 200, enabled.text
    return body["secret"], body["recovery_codes"]


def test_login_requires_the_second_factor_once_enabled(client, admin):
    _enable(client, admin)
    assert client.get("/api/auth/totp").json() == {"enabled": True, "pending": False}

    client.cookies.clear()
    missing = client.post("/api/auth/login", json={"username": "admin", "password": "supersecret123"})
    assert missing.status_code == 401
    assert missing.json()["detail"]["code"] == "TOTP_REQUIRED"

    wrong = client.post("/api/auth/login", json={"username": "admin", "password": "supersecret123", "code": "000000"})
    assert wrong.status_code == 401
    assert wrong.json()["detail"]["code"] == "TOTP_INVALID"


def test_a_valid_code_completes_the_login(client, admin):
    secret, _ = _enable(client, admin)
    client.cookies.clear()
    response = client.post(
        "/api/auth/login",
        json={"username": "admin", "password": "supersecret123", "code": totp.code_at(secret)},
    )
    assert response.status_code == 200, response.text
    assert response.json()["totp"] is True
    assert client.get("/api/auth/me").json()["totp_enabled"] is True


def test_recovery_codes_are_single_use(client, admin):
    _, codes = _enable(client, admin)
    client.cookies.clear()
    first = client.post("/api/auth/login", json={"username": "admin", "password": "supersecret123", "code": codes[0]})
    assert first.status_code == 200, first.text

    client.cookies.clear()
    second = client.post("/api/auth/login", json={"username": "admin", "password": "supersecret123", "code": codes[0]})
    assert second.status_code == 401


def test_disabling_needs_the_password(client, admin):
    _enable(client, admin)
    bad = client.post("/api/auth/totp/disable", json={"password": "nope"}, headers={"x-csrf-token": admin})
    assert bad.status_code == 400
    ok = client.post(
        "/api/auth/totp/disable",
        json={"password": "supersecret123", "code": "000000"},
        headers={"x-csrf-token": admin},
    )
    assert ok.status_code == 400  # the code is checked too
    secret, _ = _enable(client, admin)
    done = client.post(
        "/api/auth/totp/disable",
        json={"password": "supersecret123", "code": totp.code_at(secret)},
        headers={"x-csrf-token": admin},
    )
    assert done.status_code == 200, done.text
    assert client.get("/api/auth/totp").json()["enabled"] is False


def test_setup_before_enable_is_pending(client, admin):
    response = client.post("/api/auth/totp/setup", headers={"x-csrf-token": admin})
    assert response.status_code == 200
    assert client.get("/api/auth/totp").json() == {"enabled": False, "pending": True}
