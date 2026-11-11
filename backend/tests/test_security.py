from __future__ import annotations

import pytest
from app.security.auth import AuthService
from app.security.crypto import SecretBox
from app.security.limits import LoginThrottle


def test_secret_box_roundtrip():
    box = SecretBox("first-secret")
    token = box.encrypt("session-payload")
    assert token != "session-payload"
    assert SecretBox("first-secret").decrypt(token) == "session-payload"


def test_secret_box_rejects_other_key():
    token = SecretBox("first-secret").encrypt("payload")
    with pytest.raises(ValueError):
        SecretBox("another-secret").decrypt(token)


def test_password_hashing():
    auth = AuthService("secret", 3600)
    digest = auth.hash_password("hunter2hunter2")
    assert digest != "hunter2hunter2"
    assert auth.verify_password(digest, "hunter2hunter2")
    assert not auth.verify_password(digest, "wrong-password")


def test_session_roundtrip_and_tamper():
    auth = AuthService("secret", max_age=3600)
    token = auth.issue_session(42)
    assert auth.read_session(token) == 42
    assert auth.read_session(token + "x") is None
    assert auth.read_session(None) is None
    assert auth.read_session(AuthService("other", 3600).issue_session(1)) is None


def test_csrf_comparison():
    auth = AuthService("secret", 3600)
    token = auth.new_csrf_token()
    assert auth.csrf_ok(token, token)
    assert not auth.csrf_ok(token, "nope")
    assert not auth.csrf_ok(None, token)

def test_login_throttle_locks_after_repeated_failures():
    now = [0.0]
    guard = LoginThrottle(clock=lambda: now[0])
    for _ in range(4):
        assert guard.record_failure("Admin") == 0.0
    assert guard.retry_after("admin") == 0.0
    assert guard.record_failure("admin") == 60.0
    assert guard.retry_after("ADMIN") == 60.0
    now[0] += 30.0
    assert guard.retry_after("admin") == 30.0
    now[0] += 31.0
    assert guard.retry_after("admin") == 0.0
    # still inside the window, so the next failure doubles the lockout
    assert guard.record_failure("admin") == 120.0


def test_login_throttle_forgets_a_successful_login():
    guard = LoginThrottle()
    for _ in range(4):
        guard.record_failure("admin")
    guard.reset("ADMIN")
    assert guard.failures("admin") == 0
    assert guard.retry_after("admin") == 0.0


def test_login_throttle_forgets_stale_failures():
    now = [0.0]
    guard = LoginThrottle(clock=lambda: now[0])
    for _ in range(5):
        guard.record_failure("admin")
    now[0] += 16 * 60.0
    assert guard.failures("admin") == 0
    assert guard.record_failure("admin") == 0.0


def test_login_throttle_caps_the_lockout():
    guard = LoginThrottle(clock=lambda: 0.0)
    lockouts = [guard.record_failure("admin") for _ in range(20)]
    assert lockouts[:4] == [0.0, 0.0, 0.0, 0.0]
    assert lockouts[4] == 60.0
    assert lockouts[5] == 120.0
    assert lockouts[-1] == 15 * 60.0
    assert all(value <= 15 * 60.0 for value in lockouts)
