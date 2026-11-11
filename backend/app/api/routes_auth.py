"""First-run setup and admin session endpoints."""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.api.deps import current_user, get_auth, get_box, get_config, get_db
from app.api.schemas import (
    AuthStateOut,
    LoginOut,
    MeOut,
    OkOut,
    SetupOut,
    TotpSetupOut,
    TotpStatusOut,
    TotpToggleOut,
)
from app.db.models import AdminUser
from app.db.session import Database
from app.security import totp
from app.security.auth import CSRF_COOKIE, SESSION_COOKIE, AuthService
from app.security.crypto import SecretBox
from app.security.limits import LoginThrottle
from app.utils import now

router = APIRouter(prefix="/api/auth", tags=["auth"])


class SetupRequest(BaseModel):
    username: str = Field(min_length=3, max_length=64)
    password: str = Field(min_length=8, max_length=256)


class LoginRequest(BaseModel):
    username: str
    password: str
    # Second factor: a 6-digit TOTP code or one of the recovery codes.
    code: str | None = None


class TotpCode(BaseModel):
    code: str = Field(min_length=6, max_length=16)


class TotpDisable(BaseModel):
    password: str
    code: str | None = None


def _throttle(request: Request) -> LoginThrottle:
    """One guard per app instance; created on first use so tests stay isolated."""
    throttle = getattr(request.app.state, "login_throttle", None)
    if throttle is None:
        throttle = request.app.state.login_throttle = LoginThrottle()
    return throttle


def _throttled(retry_after: float) -> HTTPException:
    seconds = max(1, int(round(retry_after)))
    return HTTPException(
        status.HTTP_429_TOO_MANY_REQUESTS,
        {"code": "LOGIN_THROTTLED", "message": f"登录尝试过于频繁，请 {seconds} 秒后再试", "retry_after": seconds},
        headers={"Retry-After": str(seconds)},
    )


def _second_factor_ok(user: AdminUser, code: str | None, box: SecretBox) -> bool:
    """TOTP code, or a recovery code that is burned on first use."""
    if not user.totp_secret_enc or not code:
        return False
    try:
        secret = box.decrypt(user.totp_secret_enc)
    except ValueError:
        return False
    if totp.verify(secret, code):
        return True
    hashed = totp.hash_recovery(code)
    codes = list(user.totp_recovery or [])
    if hashed in codes:
        codes.remove(hashed)
        user.totp_recovery = codes
        return True
    return False


def _set_session(
    response: Response, auth: AuthService, user: AdminUser, secure: bool, rotate_csrf: bool = True
) -> str:
    token = auth.issue_session(user.id, user.session_version or 0)
    csrf = auth.new_csrf_token()
    response.set_cookie(
        SESSION_COOKIE,
        token,
        max_age=auth.max_age,
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
    )
    if rotate_csrf:
        response.set_cookie(
            CSRF_COOKIE,
            csrf,
            max_age=auth.max_age,
            httponly=False,
            samesite="lax",
            secure=secure,
            path="/",
        )
    return csrf


@router.get("/state", response_model=AuthStateOut)
async def state(
    request: Request,
    db: Database = Depends(get_db),
    auth: AuthService = Depends(get_auth),
):
    config = get_config()
    async with db.read() as session:
        total = await session.scalar(select(func.count(AdminUser.id)))
    token = request.cookies.get(SESSION_COOKIE)
    user_id = auth.read_session(token)
    authenticated = False
    if user_id is not None:
        async with db.read() as session:
            user = await session.get(AdminUser, user_id)
        # Same rule as current_user: a bumped session_version revokes the cookie,
        # otherwise the shell would render an authenticated UI whose every request 401s.
        authenticated = user is not None and auth.read_session_version(token) == (user.session_version or 0)
    return {
        "needs_setup": not total,
        "authenticated": authenticated,
        "public_api": config.uses_public_api,
        "api_id": config.telegram_api_id,
        "app_name": config.app_name,
    }


@router.post("/setup", response_model=SetupOut)
async def setup(
    payload: SetupRequest,
    response: Response,
    db: Database = Depends(get_db),
    auth: AuthService = Depends(get_auth),
):
    config = get_config()
    async with db.write() as session:
        total = await session.scalar(select(func.count(AdminUser.id)))
        if total:
            raise HTTPException(status.HTTP_409_CONFLICT, "an admin account already exists")
        user = AdminUser(username=payload.username.strip(), password_hash=auth.hash_password(payload.password))
        session.add(user)
        await session.flush()
    _set_session(response, auth, user, config.cookie_secure)
    return {"ok": True, "username": payload.username.strip()}


def _login_failed(guard: LoginThrottle, key: str, detail: dict) -> HTTPException:
    """Count a failed attempt; once the budget is gone the reply is a 429."""
    lockout = guard.record_failure(key)
    if lockout:
        return _throttled(lockout)
    left = max(0, guard.max_failures - guard.failures(key))
    return HTTPException(status.HTTP_401_UNAUTHORIZED, {**detail, "remaining": left})


@router.post("/login", response_model=LoginOut)
async def login(
    payload: LoginRequest,
    request: Request,
    response: Response,
    db: Database = Depends(get_db),
    auth: AuthService = Depends(get_auth),
    box: SecretBox = Depends(get_box),
):
    config = get_config()
    guard = _throttle(request)
    key = payload.username.strip()
    wait = guard.retry_after(key)
    if wait > 0:
        raise _throttled(wait)
    async with db.write() as session:
        user = await session.scalar(select(AdminUser).where(AdminUser.username == key))
        if user is None or not auth.verify_password(user.password_hash, payload.password):
            raise _login_failed(guard, key, {"code": "LOGIN_INVALID", "message": "用户名或密码不正确"})
        if user.totp_enabled:
            if not payload.code:
                # Not a failed attempt: the password was right, the code is just missing.
                raise HTTPException(
                    status.HTTP_401_UNAUTHORIZED,
                    {"code": "TOTP_REQUIRED", "message": "请输入两步验证码"},
                )
            if not _second_factor_ok(user, payload.code, box):
                raise _login_failed(guard, key, {"code": "TOTP_INVALID", "message": "验证码不正确或已过期"})
            session.add(user)
        user.last_login_at = now()
        session.add(user)
    guard.reset(key)
    _set_session(response, auth, user, config.cookie_secure)
    return {"ok": True, "totp": bool(user.totp_enabled)}


@router.post("/logout", response_model=OkOut)
async def logout(
    request: Request,
    response: Response,
    db: Database = Depends(get_db),
    auth: AuthService = Depends(get_auth),
):
    """Sign out, and revoke the cookie everywhere: a copied cookie stops working too."""
    user_id = auth.read_session(request.cookies.get(SESSION_COOKIE))
    if user_id is not None:
        async with db.write() as session:
            row = await session.get(AdminUser, user_id)
            if row is not None:
                row.session_version = (row.session_version or 0) + 1
    response.delete_cookie(SESSION_COOKIE, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")
    return {"ok": True}


@router.get("/me", response_model=MeOut)
async def me(user: AdminUser = Depends(current_user)):
    return {"id": user.id, "username": user.username, "totp_enabled": bool(user.totp_enabled)}


@router.get("/totp", response_model=TotpStatusOut)
async def totp_status(user: AdminUser = Depends(current_user)):
    return {
        "enabled": bool(user.totp_enabled),
        "pending": bool(user.totp_secret_enc) and not user.totp_enabled,
    }


@router.post("/totp/setup", response_model=TotpSetupOut)
async def totp_setup(
    db: Database = Depends(get_db),
    box: SecretBox = Depends(get_box),
    user: AdminUser = Depends(current_user),
    auth: AuthService = Depends(get_auth),
):
    """Create a secret and hand out recovery codes; nothing is enforced yet."""
    secret = totp.new_secret()
    codes = totp.new_recovery_codes()
    async with db.write() as session:
        row = await session.get(AdminUser, user.id)
        row.totp_secret_enc = box.encrypt(secret)
        row.totp_enabled = False
        row.totp_recovery = [totp.hash_recovery(code) for code in codes]
    config = get_config()
    return {
        "secret": secret,
        "otpauth_url": totp.provisioning_uri(secret, user.username, config.app_name),
        "recovery_codes": codes,
    }


@router.post("/totp/enable", response_model=TotpToggleOut)
async def totp_enable(
    payload: TotpCode,
    response: Response,
    db: Database = Depends(get_db),
    box: SecretBox = Depends(get_box),
    user: AdminUser = Depends(current_user),
    auth: AuthService = Depends(get_auth),
):
    async with db.write() as session:
        row = await session.get(AdminUser, user.id)
        if not row.totp_secret_enc:
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "请先生成密钥")
        if not _second_factor_ok(row, payload.code, box):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "验证码不正确或已过期")
        row.totp_enabled = True
        # A security change invalidates every other browser; this one gets a cookie
        # signed with the new version so it does not log itself out.
        row.session_version = (row.session_version or 0) + 1
        _set_session(response, auth, row, get_config().cookie_secure, rotate_csrf=False)
    return {"ok": True, "enabled": True}


@router.post("/totp/disable", response_model=TotpToggleOut)
async def totp_disable(
    payload: TotpDisable,
    response: Response,
    db: Database = Depends(get_db),
    box: SecretBox = Depends(get_box),
    user: AdminUser = Depends(current_user),
    auth: AuthService = Depends(get_auth),
):
    async with db.write() as session:
        row = await session.get(AdminUser, user.id)
        if not auth.verify_password(row.password_hash, payload.password):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "密码不正确")
        if row.totp_enabled and not _second_factor_ok(row, payload.code, box):
            raise HTTPException(status.HTTP_400_BAD_REQUEST, "验证码不正确或已过期")
        row.totp_secret_enc = None
        row.totp_enabled = False
        row.totp_recovery = None
        row.session_version = (row.session_version or 0) + 1
        _set_session(response, auth, row, get_config().cookie_secure, rotate_csrf=False)
    return {"ok": True, "enabled": False}
