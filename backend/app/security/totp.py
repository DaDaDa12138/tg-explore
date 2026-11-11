"""RFC 6238 TOTP for the admin login, without a third-party dependency.

The panel is reachable from the LAN and holds a logged-in Telegram account, so a
password alone is thin protection. The secret is stored encrypted with the same
key as the Telegram sessions; recovery codes are stored as SHA-256 hashes because
they are single-use and high entropy.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import secrets
import struct
import time
from urllib.parse import quote, urlencode

DIGITS = 6
STEP = 30
WINDOW = 1
RECOVERY_CODES = 8


def new_secret(length: int = 20) -> str:
    return base64.b32encode(secrets.token_bytes(length)).decode("ascii").rstrip("=")


def _key(secret: str) -> bytes:
    padded = secret.upper().replace(" ", "") + "=" * (-len(secret) % 8)
    return base64.b32decode(padded)


def _hotp(key: bytes, counter: int, digits: int = DIGITS) -> str:
    digest = hmac.new(key, struct.pack(">Q", counter), hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    value = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(value % (10**digits)).zfill(digits)


def code_at(secret: str, at: float | None = None) -> str:
    moment = time.time() if at is None else at
    return _hotp(_key(secret), int(moment // STEP))


def verify(secret: str, code: str, at: float | None = None, window: int = WINDOW) -> bool:
    """Accept the current code plus/minus one step for clock drift."""
    cleaned = (code or "").strip().replace(" ", "")
    if len(cleaned) != DIGITS or not cleaned.isdigit():
        return False
    moment = time.time() if at is None else at
    counter = int(moment // STEP)
    key = _key(secret)
    return any(hmac.compare_digest(_hotp(key, counter + drift), cleaned) for drift in range(-window, window + 1))


def provisioning_uri(secret: str, account: str, issuer: str) -> str:
    label = quote(f"{issuer}:{account}")
    query = urlencode(
        {"secret": secret, "issuer": issuer, "algorithm": "SHA1", "digits": DIGITS, "period": STEP}
    )
    return f"otpauth://totp/{label}?{query}"


def new_recovery_codes(count: int = RECOVERY_CODES) -> list[str]:
    return [secrets.token_hex(5) for _ in range(count)]


def hash_recovery(code: str) -> str:
    return hashlib.sha256((code or "").strip().lower().encode()).hexdigest()
