"""Runtime-editable settings kept in the database.

Only a handful of knobs live here (currently the Telegram proxy). Everything else
is an environment variable so it can be pinned in docker-compose. Values are
stored as JSON in app_settings; secrets are encrypted with the same master key as
the account sessions.
"""
from __future__ import annotations

import logging
from typing import Any
from urllib.parse import unquote, urlparse

from app.db.models import AppSetting
from app.db.session import Database
from app.security.crypto import SecretBox
from app.utils import now

log = logging.getLogger(__name__)

PROXY_KEY = "proxy"
PROXY_MODES = ("none", "socks5", "http", "mtproxy")
DEFAULT_PROXY: dict[str, Any] = {
    "mode": "none",
    "host": "",
    "port": 0,
    "username": "",
    "password_enc": "",
    "secret_enc": "",
}


def _empty_proxy() -> dict[str, Any]:
    return dict(DEFAULT_PROXY)


def validate_proxy(payload: dict[str, Any]) -> list[str]:
    """Return human readable problems; an empty list means the proxy is usable."""
    mode = str(payload.get("mode") or "none").lower()
    if mode not in PROXY_MODES:
        return [f"未知的代理类型：{mode}"]
    if mode == "none":
        return []
    problems: list[str] = []
    if not str(payload.get("host") or "").strip():
        problems.append("请填写代理主机地址")
    try:
        port = int(payload.get("port") or 0)
        if not 0 < port < 65536:
            problems.append("端口必须在 1-65535 之间")
    except (TypeError, ValueError):
        problems.append("端口必须是数字")
    if mode == "mtproxy" and not str(payload.get("secret") or payload.get("secret_enc") or "").strip():
        problems.append("MTProxy 需要填写 secret")
    return problems


def _public(record: dict[str, Any] | None) -> dict[str, Any]:
    record = record or _empty_proxy()
    return {
        "mode": record.get("mode") or "none",
        "host": record.get("host") or "",
        "port": int(record.get("port") or 0),
        "username": record.get("username") or "",
        "password_set": bool(record.get("password_enc")),
        "secret_set": bool(record.get("secret_enc")),
    }


async def save_setting(db: Database, key: str, value: dict[str, Any]) -> None:
    async with db.write() as session:
        row = await session.get(AppSetting, key)
        if row is None:
            session.add(AppSetting(key=key, value=value, updated_at=now()))
        else:
            row.value = value
            row.updated_at = now()


async def get_proxy_record(db: Database) -> dict[str, Any]:
    async with db.read() as session:
        row = await session.get(AppSetting, PROXY_KEY)
    return dict(row.value or {}) if row is not None else _empty_proxy()


async def get_proxy_public(db: Database) -> dict[str, Any]:
    return _public(await get_proxy_record(db))


async def save_proxy(db: Database, box: SecretBox, payload: dict[str, Any]) -> dict[str, Any]:
    """Persist a proxy config; an empty password keeps the stored one."""
    previous = await get_proxy_record(db)
    mode = str(payload.get("mode") or "none").lower()
    record = _empty_proxy()
    record["mode"] = mode
    if mode != "none":
        record["host"] = str(payload.get("host") or "").strip()
        record["port"] = int(payload.get("port") or 0)
        record["username"] = str(payload.get("username") or "").strip()
        password = str(payload.get("password") or "")
        if password:
            record["password_enc"] = box.encrypt(password)
        elif previous.get("mode") == mode:
            record["password_enc"] = previous.get("password_enc") or ""
        secret = str(payload.get("secret") or "")
        if secret:
            record["secret_enc"] = box.encrypt(secret)
        elif previous.get("mode") == mode:
            record["secret_enc"] = previous.get("secret_enc") or ""
    await save_setting(db, PROXY_KEY, record)
    return _public(record)


def decrypt_proxy(record: dict[str, Any] | None, box: SecretBox) -> dict[str, Any] | None:
    """Return the config Telethon needs, or None when no proxy is configured."""
    record = record or {}
    mode = str(record.get("mode") or "none").lower()
    if mode == "none":
        return None
    host = str(record.get("host") or "").strip()
    port = int(record.get("port") or 0)
    if not host or not port:
        return None
    out: dict[str, Any] = {"mode": mode, "host": host, "port": port, "username": record.get("username") or ""}
    for field, target in (("password_enc", "password"), ("secret_enc", "secret")):
        raw = record.get(field) or ""
        if not raw:
            continue
        try:
            out[target] = box.decrypt(raw)
        except ValueError:
            log.warning("cannot decrypt %s of the stored proxy, ignoring it", field)
    return out


def parse_proxy_url(value: str | None) -> dict[str, Any] | None:
    """Parse TELEGRAM_PROXY: socks5://user:pass@host:1080, http://host:3128, mtproxy://host:port:secret."""
    text = (value or "").strip()
    if not text:
        return None
    if text.startswith("mtproxy://"):
        parts = text[len("mtproxy://") :].split(":")
        if len(parts) < 3:
            log.warning("TELEGRAM_PROXY mtproxy value must be mtproxy://host:port:secret")
            return None
        host, port, secret = parts[0], parts[1], ":".join(parts[2:])
        return {"mode": "mtproxy", "host": host, "port": int(port or 0), "secret": secret, "username": ""}
    parsed = urlparse(text)
    scheme = (parsed.scheme or "").lower()
    if scheme not in ("socks5", "socks5h", "http", "https"):
        log.warning("TELEGRAM_PROXY scheme %r is not supported", scheme)
        return None
    mode = "socks5" if scheme.startswith("socks") else "http"
    return {
        "mode": mode,
        "host": parsed.hostname or "",
        "port": parsed.port or 0,
        "username": unquote(parsed.username or ""),
        "password": unquote(parsed.password or ""),
    }


async def effective_proxy(db: Database, box: SecretBox, env_value: str | None) -> dict[str, Any] | None:
    """Database setting wins; the environment variable is the fallback."""
    record = await get_proxy_record(db)
    if str(record.get("mode") or "none") != "none":
        return decrypt_proxy(record, box)
    return parse_proxy_url(env_value)
