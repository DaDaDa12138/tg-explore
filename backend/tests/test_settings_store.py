"""Proxy settings: validation, encryption at rest and env fallback."""
from __future__ import annotations

from app.security.crypto import SecretBox
from app.settings_store import (
    decrypt_proxy,
    effective_proxy,
    get_proxy_public,
    parse_proxy_url,
    save_proxy,
    validate_proxy,
)


def test_validate_proxy_rejects_incomplete_configs():
    assert validate_proxy({"mode": "none"}) == []
    assert validate_proxy({"mode": "socks5", "host": "127.0.0.1", "port": 1080}) == []
    assert validate_proxy({"mode": "teleport"}) == ["未知的代理类型：teleport"]
    problems = validate_proxy({"mode": "socks5", "host": "", "port": 0})
    assert "请填写代理主机地址" in problems
    assert "端口必须在 1-65535 之间" in problems
    assert validate_proxy({"mode": "mtproxy", "host": "h", "port": 443}) == ["MTProxy 需要填写 secret"]


def test_parse_proxy_url_understands_every_scheme():
    assert parse_proxy_url(None) is None
    assert parse_proxy_url("") is None
    socks = parse_proxy_url("socks5://user:p%40ss@10.0.0.1:1080")
    assert socks == {"mode": "socks5", "host": "10.0.0.1", "port": 1080, "username": "user", "password": "p@ss"}
    http = parse_proxy_url("http://10.0.0.2:3128")
    assert http["mode"] == "http" and http["port"] == 3128
    mt = parse_proxy_url("mtproxy://10.0.0.3:443:ee1122")
    assert mt == {"mode": "mtproxy", "host": "10.0.0.3", "port": 443, "secret": "ee1122", "username": ""}
    assert parse_proxy_url("ftp://host:21") is None


async def test_save_proxy_encrypts_the_secret_and_keeps_it(db):
    box = SecretBox("unit-test-secret")
    public = await save_proxy(
        db,
        box,
        {"mode": "socks5", "host": "10.0.0.1", "port": 1080, "username": "u", "password": "p"},
    )
    assert public["password_set"] is True
    assert "password" not in public

    record = await get_proxy_public(db)
    assert record["host"] == "10.0.0.1"
    assert record["password_set"] is True

    # Re-saving without a password keeps the stored secret.
    await save_proxy(db, box, {"mode": "socks5", "host": "10.0.0.9", "port": 1081, "username": "u"})
    decrypted = await effective_proxy(db, box, None)
    assert decrypted == {
        "mode": "socks5",
        "host": "10.0.0.9",
        "port": 1081,
        "username": "u",
        "password": "p",
    }


async def test_effective_proxy_prefers_the_database_over_the_environment(db):
    box = SecretBox("unit-test-secret")
    assert await effective_proxy(db, box, "socks5://env:1080") is not None
    await save_proxy(db, box, {"mode": "none"})
    assert await effective_proxy(db, box, "socks5://env:1080") is not None
    await save_proxy(db, box, {"mode": "http", "host": "db.local", "port": 8080})
    assert (await effective_proxy(db, box, "socks5://env:1080"))["host"] == "db.local"


def test_decrypt_proxy_ignores_an_undecryptable_secret():
    box = SecretBox("one-key")
    other = SecretBox("another-key")
    record = {"mode": "socks5", "host": "h", "port": 1080, "password_enc": other.encrypt("secret")}
    assert decrypt_proxy(record, box) == {"mode": "socks5", "host": "h", "port": 1080, "username": ""}
    assert decrypt_proxy({"mode": "none"}, box) is None
    assert decrypt_proxy({"mode": "socks5", "host": "", "port": 0}, box) is None
