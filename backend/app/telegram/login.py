"""Interactive login state machine driven by the web UI.

Two flows are supported:

* phone + code (+ optional 2FA password), three HTTP calls in sequence;
* QR code, where the user scans with an already logged-in Telegram app.

All the state between the calls lives in memory for at most LOGIN_TTL seconds;
nothing about the password is ever persisted.
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any

from telethon import errors, types
from telethon.sessions import StringSession

from app.telegram.client import build_client
from app.telegram.errors import TgError, classify
from app.utils import now, utc_iso

log = logging.getLogger(__name__)

LOGIN_TTL = 15 * 60
# A QR token lives about 30 seconds; recreate it slightly before it dies so the
# user never scans a code that expires between the scan and the confirmation.
QR_REFRESH_MARGIN = 2.0


class LoginError(Exception):
    def __init__(self, code: str, message: str, *, status: str = "error", **extra: Any) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.extra = extra

    def payload(self) -> dict[str, Any]:
        return {"code": self.code, "message": self.message, "status": self.status, **self.extra}


@dataclass
class PendingLogin:
    phone: str
    client: Any
    phone_code_hash: str
    code_type: str = "app"
    email_pattern: str | None = None
    next_send_at: datetime | None = None
    password_hint: str | None = None
    created_at: datetime = field(default_factory=now)

    @property
    def expired(self) -> bool:
        return now() - self.created_at > timedelta(seconds=LOGIN_TTL)


@dataclass
class QrSession:
    login_id: str
    client: Any
    qr: Any
    url: str
    expires_at: datetime
    status: str = "waiting"
    code: str = ""
    message: str = ""
    hint: str | None = None
    account: dict[str, Any] | None = None
    task: asyncio.Task | None = None
    created_at: datetime = field(default_factory=now)

    @property
    def expired(self) -> bool:
        return now() - self.created_at > timedelta(seconds=LOGIN_TTL)


def _naive_utc(value: datetime | None) -> datetime:
    if value is None:
        return now()
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


class LoginManager:
    def __init__(self, api_id: int, api_hash: str, device_model: str, system_version: str) -> None:
        self.api_id = api_id
        self.api_hash = api_hash
        self.device_model = device_model
        self.system_version = system_version
        self.proxy: dict[str, Any] | None = None
        self._pending: dict[str, PendingLogin] = {}
        self._qr: dict[str, QrSession] = {}
        # Login ids whose result has already been written to the database.
        self._qr_done: set[str] = set()
        self._lock = asyncio.Lock()

    def _new_client(self):
        client = build_client(
            api_id=self.api_id,
            api_hash=self.api_hash,
            session=StringSession(),
            device_model=self.device_model,
            system_version=self.system_version,
            catch_up=False,
            proxy=self.proxy,
        )
        client.parse_mode = None
        return client

    async def _drop(self, phone: str) -> None:
        pending = self._pending.pop(phone, None)
        if pending is not None:
            try:
                await pending.client.disconnect()
            except Exception:  # pragma: no cover - best effort
                pass

    async def close_all(self) -> None:
        async with self._lock:
            for phone in list(self._pending):
                await self._drop(phone)
            for login_id in list(self._qr):
                await self._drop_qr(login_id)

    # -- phone + code ------------------------------------------------------
    async def start(self, phone: str, *, force_sms: bool = False) -> dict[str, Any]:
        phone = phone.strip()
        async with self._lock:
            await self._drop(phone)
            client = self._new_client()
            try:
                await client.connect()
                sent = await client.send_code_request(phone, force_sms=force_sms)
            except Exception as exc:
                await client.disconnect()
                raise self._wrap(exc) from exc

            code_type, email_pattern = self._describe_code_type(sent.type)
            pending = PendingLogin(
                phone=phone,
                client=client,
                phone_code_hash=sent.phone_code_hash,
                code_type=code_type,
                email_pattern=email_pattern,
                next_send_at=now() + timedelta(seconds=getattr(sent, "timeout", 60) or 60),
            )
            self._pending[phone] = pending
            return {
                "status": "code_sent",
                "phone": phone,
                "code_type": code_type,
                "email_pattern": email_pattern,
                "next_send_at": utc_iso(pending.next_send_at),
                "length": getattr(sent.type, "length", None),
            }

    async def verify_code(self, phone: str, code: str) -> dict[str, Any]:
        pending = self._pending.get(phone.strip())
        if pending is None or pending.expired:
            raise LoginError("LOGIN_EXPIRED", "登录会话已过期，请重新发送验证码", status="expired")
        try:
            await pending.client.sign_in(
                phone=pending.phone,
                code=code.strip(),
                phone_code_hash=pending.phone_code_hash,
            )
        except errors.SessionPasswordNeededError:
            hint = await self._password_hint(pending.client)
            pending.password_hint = hint
            return {"status": "password_required", "hint": hint}
        except Exception as exc:
            raise self._wrap(exc) from exc
        return await self._finish(pending)

    async def verify_password(self, phone: str, password: str) -> dict[str, Any]:
        pending = self._pending.get(phone.strip())
        if pending is None or pending.expired:
            raise LoginError("LOGIN_EXPIRED", "登录会话已过期，请重新登录", status="expired")
        try:
            await pending.client.sign_in(password=password)
        except errors.PasswordHashInvalidError as exc:
            raise LoginError("PASSWORD_INVALID", "两步验证密码不正确", status="password_required") from exc
        except Exception as exc:
            raise self._wrap(exc) from exc
        return await self._finish(pending)

    async def cancel(self, phone: str) -> None:
        async with self._lock:
            await self._drop(phone.strip())

    # -- QR code -----------------------------------------------------------
    async def start_qr(self) -> dict[str, Any]:
        """Export a login token and start waiting for it to be imported."""
        await self._gc_qr()
        client = self._new_client()
        try:
            await client.connect()
            qr = await client.qr_login()
        except Exception as exc:
            try:
                await client.disconnect()
            except Exception:  # best effort
                pass
            raise self._wrap(exc) from exc

        session = QrSession(
            login_id=uuid.uuid4().hex,
            client=client,
            qr=qr,
            url=qr.url,
            expires_at=_naive_utc(qr.expires),
        )
        self._qr[session.login_id] = session
        session.task = asyncio.create_task(self._qr_watch(session), name=f"qr-login-{session.login_id[:8]}")
        log.info("qr login %s started", session.login_id[:8])
        return self.qr_payload(session)

    def qr_payload(self, session: QrSession) -> dict[str, Any]:
        return {
            "login_id": session.login_id,
            "status": session.status,
            "url": session.url,
            "expires_at": utc_iso(session.expires_at),
            "hint": session.hint,
            "code": session.code,
            "message": session.message,
            "account": session.account,
        }

    async def qr_status(self, login_id: str) -> dict[str, Any]:
        session = self._qr.get(login_id)
        if session is None or session.expired:
            raise LoginError("LOGIN_EXPIRED", "二维码已失效，请刷新重试", status="expired")
        return self.qr_payload(session)

    async def qr_password(self, login_id: str, password: str) -> dict[str, Any]:
        session = self._qr.get(login_id)
        if session is None or session.expired:
            raise LoginError("LOGIN_EXPIRED", "二维码已失效，请刷新重试", status="expired")
        if session.status != "password_required":
            raise LoginError("QR_NOT_READY", "请先用手机扫码确认登录", status=session.status)
        try:
            await session.client.sign_in(password=password)
        except errors.PasswordHashInvalidError as exc:
            raise LoginError("PASSWORD_INVALID", "两步验证密码不正确", status="password_required") from exc
        except Exception as exc:
            raise self._wrap(exc) from exc
        session.account = await self._payload(session.client, phone=None)
        session.status = "authorized"
        session.hint = None
        await self._drop_qr(login_id, keep=True)
        return self.qr_payload(session)

    def claim_qr_result(self, login_id: str) -> dict[str, Any] | None:
        """Hand the finished login to the API exactly once, so it is stored once."""
        session = self._qr.get(login_id)
        if session is None or session.status != "authorized" or not session.account:
            return None
        if login_id in self._qr_done:
            return None
        self._qr_done.add(login_id)
        return session.account

    async def cancel_qr(self, login_id: str) -> None:
        async with self._lock:
            await self._drop_qr(login_id)

    async def _qr_watch(self, session: QrSession) -> None:
        """Keep the token alive and pick up the moment the user scans it."""
        while True:
            remaining = (session.expires_at - now()).total_seconds()
            if remaining <= QR_REFRESH_MARGIN:
                try:
                    await session.qr.recreate()
                except Exception as exc:
                    wrapped = self._wrap(exc)
                    session.status = "error"
                    session.code = wrapped.code
                    session.message = wrapped.message
                    return
                session.url = session.qr.url
                session.expires_at = _naive_utc(session.qr.expires)
                continue
            try:
                await session.qr.wait(timeout=min(remaining, 60.0))
            except asyncio.TimeoutError:
                continue
            except errors.SessionPasswordNeededError:
                session.status = "password_required"
                session.hint = await self._password_hint(session.client)
                log.info("qr login %s needs the 2FA password", session.login_id[:8])
                return
            except Exception as exc:
                wrapped = self._wrap(exc)
                session.status = "error"
                session.code = wrapped.code
                session.message = wrapped.message
                log.warning("qr login %s failed: %s", session.login_id[:8], wrapped.message)
                return
            session.account = await self._payload(session.client, phone=None)
            session.status = "authorized"
            await self._drop_qr(session.login_id, keep=True)
            log.info("qr login %s authorized", session.login_id[:8])
            return

    async def _drop_qr(self, login_id: str, *, keep: bool = False) -> None:
        session = self._qr.pop(login_id, None)
        if not keep:
            self._qr_done.discard(login_id)
        if session is None:
            return
        task = session.task
        if task is not None and task is not asyncio.current_task():
            task.cancel()
            # asyncio.wait never raises the task's own exception, and it still
            # propagates a cancellation of the caller.
            await asyncio.wait({task}, timeout=5)
        try:
            await session.client.disconnect()
        except Exception:  # pragma: no cover - best effort
            pass
        if keep:
            # Keep the finished session around briefly so the UI can read the
            # result once more; _gc_qr() removes it later.
            session.task = None
            self._qr[login_id] = session

    async def _gc_qr(self) -> None:
        for login_id, session in list(self._qr.items()):
            if session.expired:
                await self._drop_qr(login_id)

    # -- shared ------------------------------------------------------------
    async def _finish(self, pending: PendingLogin) -> dict[str, Any]:
        payload = await self._payload(pending.client, phone=pending.phone)
        async with self._lock:
            await self._drop(pending.phone)
        return payload

    async def _payload(self, client, *, phone: str | None) -> dict[str, Any]:
        me = await client.get_me()
        return {
            "status": "authorized",
            "phone": phone or getattr(me, "phone", None) or f"user{me.id}",
            "session": client.session.save(),
            "dc_id": getattr(client.session, "dc_id", None),
            "tg_user_id": me.id,
            "username": me.username,
            "first_name": me.first_name,
            "last_name": me.last_name,
        }

    @staticmethod
    async def _password_hint(client) -> str | None:
        try:
            pwd = await client(types.functions.account.GetPasswordRequest())
            return pwd.hint or None
        except Exception:  # pragma: no cover - hint is optional
            return None

    @staticmethod
    def _describe_code_type(sent_type: Any) -> tuple[str, str | None]:
        if isinstance(sent_type, types.auth.SentCodeTypeApp):
            return "app", None
        if isinstance(sent_type, types.auth.SentCodeTypeSms):
            return "sms", None
        if isinstance(sent_type, types.auth.SentCodeTypeCall):
            return "call", None
        if isinstance(sent_type, types.auth.SentCodeTypeFlashCall):
            return "flash_call", None
        if isinstance(sent_type, types.auth.SentCodeTypeEmailCode):
            return "email", getattr(sent_type, "email_pattern", None)
        if isinstance(sent_type, types.auth.SentCodeTypeFragmentSms):
            return "fragment", None
        return "unknown", None

    @staticmethod
    def _wrap(exc: Exception) -> LoginError:
        if isinstance(exc, LoginError):
            return exc
        if isinstance(exc, errors.PhoneNumberInvalidError):
            return LoginError("PHONE_INVALID", "手机号格式不正确（需要国际区号，例如 +8613800138000）")
        if isinstance(exc, errors.PhoneNumberBannedError):
            return LoginError("PHONE_BANNED", "该手机号已被 Telegram 封禁")
        if isinstance(exc, errors.PhoneCodeInvalidError):
            return LoginError("CODE_INVALID", "验证码不正确", status="code_sent")
        if isinstance(exc, errors.PhoneCodeExpiredError):
            return LoginError("CODE_EXPIRED", "验证码已过期，请重新发送", status="code_sent")
        if isinstance(exc, errors.PhoneCodeEmptyError):
            return LoginError("CODE_EMPTY", "请输入验证码", status="code_sent")
        if isinstance(exc, errors.SendCodeUnavailableError):
            return LoginError("SEND_CODE_UNAVAILABLE", "暂时无法发送验证码，请稍后重试")
        tg: TgError = classify(exc)
        if tg.code == "FLOOD_WAIT":
            return LoginError("FLOOD_WAIT", tg.message, status="code_sent", retry_after=tg.flood_seconds)
        return LoginError(tg.code, tg.message)
