"""Admin authentication: argon2 password hashes, signed session cookies, CSRF."""
from __future__ import annotations

import hmac
import secrets

from argon2 import PasswordHasher
from argon2.exceptions import VerifyMismatchError
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer

SESSION_COOKIE = "tgc_session"
CSRF_COOKIE = "tgc_csrf"
CSRF_HEADER = "x-csrf-token"


class AuthService:
    def __init__(self, secret: str, max_age: int = 7 * 24 * 3600) -> None:
        self._serializer = URLSafeTimedSerializer(secret, salt="tg-copy-session")
        self._hasher = PasswordHasher()
        self.max_age = max_age

    def hash_password(self, password: str) -> str:
        return self._hasher.hash(password)

    def verify_password(self, stored_hash: str, password: str) -> bool:
        try:
            return self._hasher.verify(stored_hash, password)
        except VerifyMismatchError:
            return False
        except Exception:
            return False

    def issue_session(self, user_id: int, version: int = 0) -> str:
        """Sign a session cookie.

        The version is the account's session_version at issue time; bumping that
        column makes every older cookie fail the check in current_user.
        """
        return self._serializer.dumps({"uid": user_id, "v": version})

    def _load(self, token: str | None) -> dict | None:
        if not token:
            return None
        try:
            data = self._serializer.loads(token, max_age=self.max_age)
        except (BadSignature, SignatureExpired):
            return None
        return data if isinstance(data, dict) else None

    def read_session(self, token: str | None) -> int | None:
        data = self._load(token)
        uid = data.get("uid") if data else None
        return int(uid) if isinstance(uid, int) else None

    def read_session_version(self, token: str | None) -> int:
        """Session generation the cookie was signed with; 0 for pre-upgrade cookies."""
        data = self._load(token)
        version = data.get("v") if data else None
        return int(version) if isinstance(version, int) else 0

    @staticmethod
    def new_csrf_token() -> str:
        return secrets.token_urlsafe(24)

    @staticmethod
    def csrf_ok(cookie_value: str | None, header_value: str | None) -> bool:
        if not cookie_value or not header_value:
            return False
        return hmac.compare_digest(cookie_value, header_value)
