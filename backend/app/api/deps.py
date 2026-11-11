"""Shared FastAPI dependencies."""
from __future__ import annotations

from fastapi import Depends, HTTPException, Request, status

from app.config import Settings, get_settings
from app.db.models import AdminUser
from app.db.session import Database
from app.security.auth import SESSION_COOKIE, AuthService
from app.telegram.runtime import RuntimeManager


def get_db(request: Request) -> Database:
    return request.app.state.db


def get_auth(request: Request) -> AuthService:
    return request.app.state.auth


def get_runtimes(request: Request) -> RuntimeManager:
    return request.app.state.runtimes


def get_login(request: Request):
    return request.app.state.login


def get_box(request: Request):
    return request.app.state.box


def get_config() -> Settings:
    """Process-wide settings, for code that has no request at hand."""
    return get_settings()


def get_app_config(request: Request) -> Settings:
    """Settings of the running app.

    `get_settings()` is cached for the process, so a test (or an embedded app) that
    builds a second app with a temporary data directory would otherwise read the
    first one's paths.
    """
    return getattr(request.app.state, "settings", None) or get_settings()


def unauthenticated(code: str = "NOT_AUTHENTICATED") -> HTTPException:
    """401 whose detail the UI can render: a stable code plus a Chinese message."""
    return HTTPException(
        status.HTTP_401_UNAUTHORIZED,
        {"code": code, "message": "登录已过期，请重新登录"},
    )


async def current_user(
    request: Request,
    db: Database = Depends(get_db),
    auth: AuthService = Depends(get_auth),
) -> AdminUser:
    token = request.cookies.get(SESSION_COOKIE)
    user_id = auth.read_session(token)
    if user_id is None:
        raise unauthenticated()
    async with db.read() as session:
        user = await session.get(AdminUser, user_id)
    if user is None:
        raise unauthenticated()
    # Logout and every 2FA change bump session_version, which invalidates cookies
    # issued before it without needing a server-side session table.
    if auth.read_session_version(token) != (user.session_version or 0):
        raise unauthenticated("SESSION_REVOKED")
    return user


