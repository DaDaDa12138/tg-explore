"""Account login flow and account management."""
from __future__ import annotations

import logging
import shutil
from datetime import timedelta

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import func, select

from app.api.deps import current_user, get_app_config, get_box, get_db, get_login, get_runtimes
from app.api.schemas import (
    AccountOut,
    AccountPauseOut,
    LoginStartOut,
    LoginStepOut,
    OkOut,
    QrLoginOut,
    SensitiveContentOut,
)
from app.config import Settings
from app.db.models import Account, Delivery, Route, Source
from app.db.session import Database
from app.security.crypto import SecretBox
from app.telegram.health import delivery_event, source_issue, success_event
from app.telegram.login import LoginError, LoginManager
from app.telegram.runtime import RuntimeManager
from app.utils import now, utc_iso

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/accounts", tags=["accounts"])


class PhoneRequest(BaseModel):
    phone: str = Field(min_length=5, max_length=32)
    force_sms: bool = False


class CodeRequest(BaseModel):
    phone: str
    code: str = Field(min_length=1, max_length=16)


class PasswordRequest(BaseModel):
    phone: str
    password: str = Field(min_length=1, max_length=256)


class QrPasswordRequest(BaseModel):
    password: str = Field(min_length=1, max_length=256)


def _error(exc: LoginError) -> HTTPException:
    return HTTPException(status.HTTP_400_BAD_REQUEST, detail=exc.payload())


async def _persist(db: Database, box: SecretBox, payload: dict) -> Account:
    async with db.write() as session:
        # One Telegram user, one row. The identity of an account is its Telegram
        # user id, not the phone string: a QR login reports the phone without a
        # "+" (8613... instead of +8613...), and phones change. Looking the row up
        # by phone alone used to insert a *second* row for the same person, and
        # deleting the old one cascaded away every folder, source, route and
        # delivery of that account. Reuse the row instead and refresh the phone.
        account = None
        if payload.get("tg_user_id"):
            account = await session.scalar(select(Account).where(Account.tg_user_id == payload["tg_user_id"]))
        if account is None:
            account = await session.scalar(select(Account).where(Account.phone == payload["phone"]))
        if account is None:
            account = Account(phone=payload["phone"])
            session.add(account)
        else:
            if account.phone != payload["phone"]:
                clash = await session.scalar(
                    select(Account).where(Account.phone == payload["phone"], Account.id != account.id)
                )
                if clash is not None:
                    raise HTTPException(
                        status.HTTP_409_CONFLICT,
                        f"手机号 {payload['phone']} 已经属于另一个账号（#{clash.id} {clash.display_name}），"
                        "请先在列表里移除那个账号再登录。",
                    )
                log.info("account %s logged in again, phone %s -> %s", account.id, account.phone, payload["phone"])
                account.phone = payload["phone"]
        account.session_enc = box.encrypt(payload["session"])
        account.dc_id = payload.get("dc_id")
        account.tg_user_id = payload.get("tg_user_id")
        account.username = payload.get("username")
        account.first_name = payload.get("first_name")
        account.last_name = payload.get("last_name")
        account.status = "offline"
        account.last_error = None
        account.last_seen_at = now()
        await session.flush()
        session.expunge(account)
        return account


@router.get("", response_model=list[AccountOut])
async def list_accounts(
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    async with db.read() as session:
        accounts = (await session.scalars(select(Account).order_by(Account.id))).all()
        counts = {}
        health_by_account = {}
        for account in accounts:
            sources = await session.scalar(select(func.count(Source.id)).where(Source.account_id == account.id))
            routes = await session.scalar(select(func.count(Route.id)).where(Route.account_id == account.id))
            pending = await session.scalar(
                select(func.count(Delivery.id))
                .join(Route, Route.id == Delivery.route_id)
                .where(Route.account_id == account.id, Delivery.status == "pending")
            )
            # Only the ones still switched on: hiding a dead channel should make the
            # warning go away, and a hidden channel is not polled anyway.
            unreadable = await session.scalar(
                select(func.count(Source.id)).where(
                    Source.account_id == account.id,
                    Source.unreadable.is_(True),
                    Source.enabled.is_(True),
                )
            )
            status_rows = (
                await session.execute(
                    select(Delivery.status, func.count(Delivery.id), func.max(Delivery.attempts))
                    .join(Route, Route.id == Delivery.route_id)
                    .where(Route.account_id == account.id)
                    .group_by(Delivery.status)
                )
            ).all()
            status_counts = {str(row[0]): int(row[1] or 0) for row in status_rows}
            pending_next = await session.scalar(
                select(func.min(Delivery.next_attempt_at))
                .join(Route, Route.id == Delivery.route_id)
                .where(Route.account_id == account.id, Delivery.status == "pending")
            )
            retrying = await session.scalar(
                select(func.count(Delivery.id))
                .join(Route, Route.id == Delivery.route_id)
                .where(
                    Route.account_id == account.id,
                    Delivery.status == "pending",
                    Delivery.attempts > 0,
                )
            )
            failed = status_counts.get("failed", 0)
            exhausted = await session.scalar(
                select(func.count(Delivery.id))
                .join(Route, Route.id == Delivery.route_id)
                .where(
                    Route.account_id == account.id,
                    Delivery.status == "failed",
                    Delivery.attempts >= settings.max_attempts,
                )
            )
            recent_rows = (
                await session.scalars(
                    select(Delivery)
                    .join(Route, Route.id == Delivery.route_id)
                    .where(
                        Route.account_id == account.id,
                        Delivery.status.in_(("pending", "failed", "skipped")),
                        Delivery.error.is_not(None),
                    )
                    .order_by(Delivery.updated_at.desc(), Delivery.id.desc())
                    .limit(20)
                )
            ).all()
            now_dt = now()
            recent_events = [
                event
                for event in (delivery_event(row, now=now_dt) for row in recent_rows)
                if event is not None
            ]
            recent_events.sort(
                key=lambda item: (
                    {"failed": 0, "pending": 1, "skipped": 2}.get(item["status"], 3),
                    -(int(item["delivery_id"] or 0)),
                )
            )
            success_rows = (
                await session.scalars(
                    select(Delivery)
                    .join(Route, Route.id == Delivery.route_id)
                    .where(Route.account_id == account.id, Delivery.status == "sent")
                    .order_by(Delivery.sent_at.desc(), Delivery.id.desc())
                    .limit(3)
                )
            ).all()
            latest_flood = max(
                (
                    item
                    for item in recent_events
                    if item["kind"] in {"rate_limit", "slow_mode"}
                ),
                key=lambda item: item["at"] or "",
                default=None,
            )
            source_error_count = await session.scalar(
                select(func.count(Source.id)).where(
                    Source.account_id == account.id,
                    Source.enabled.is_(True),
                    Source.last_error.is_not(None),
                )
            )
            latest_source = await session.scalar(
                select(Source)
                .where(
                    Source.account_id == account.id,
                    Source.enabled.is_(True),
                    Source.last_error.is_not(None),
                )
                .order_by(Source.updated_at.desc(), Source.id.desc())
                .limit(1)
            )
            catchup_kind, catchup_label = (
                source_issue(latest_source.last_error)
                if latest_source is not None
                else ("none", "未观察到读取失败")
            )
            runtime = runtimes.get(account.id)
            runtime_remaining = runtime.throttled_for() if runtime is not None else 0.0
            db_remaining = 0.0
            if account.flood_until is not None:
                db_remaining = max(0.0, (account.flood_until - now_dt).total_seconds())
            remaining = max(0.0, runtime_remaining or 0.0, db_remaining)
            flood_active: bool | None
            if remaining > 0:
                flood_active = True
            elif runtime is not None or account.flood_until is not None:
                flood_active = False
            else:
                flood_active = None
            flood_until = None
            if flood_active:
                candidate = getattr(runtime, "flood_until", None) if runtime is not None else None
                if candidate is not None and candidate > now_dt:
                    flood_until = candidate
                else:
                    flood_until = now_dt + timedelta(seconds=int(remaining))
            if latest_flood is not None:
                flood_source = "delivery_history"
                last_observed_at = latest_flood["at"]
                last_observed_seconds = latest_flood["flood_seconds"]
            else:
                flood_source = "none"
                last_observed_at = None
                last_observed_seconds = None
            if runtime_remaining and runtime_remaining > 0:
                flood_source = "runtime"
            elif db_remaining > 0:
                flood_source = "database"
            if flood_active:
                flood_label = "当前限流冷却中"
            elif flood_active is None:
                flood_label = "当前限流状态未知"
            elif latest_flood is not None:
                flood_label = "最近观察到限流，当前无冷却记录"
            else:
                flood_label = "未观察到限流"
            next_retry_at = None
            if pending_next is not None and pending_next > now_dt:
                next_retry_at = utc_iso(pending_next)
            if account.paused:
                health_state, health_label = "paused", "账号已暂停，队列不会投递"
            elif account.status in {"need_login", "banned"}:
                health_state, health_label = "blocked", "账号需要处理后才能恢复投递"
            elif flood_active:
                health_state, health_label = "cooldown", "限流冷却中，等待重试"
            elif failed:
                health_state, health_label = "degraded", "存在已失败投递"
            elif retrying:
                health_state, health_label = "retrying", "存在等待重试的投递"
            elif (unreadable or 0) or (source_error_count or 0):
                health_state, health_label = "degraded", "存在读取异常"
            else:
                health_state, health_label = "ok", "投递正常"
            health_by_account[account.id] = {
                "state": health_state,
                "label": health_label,
                "delivery": {
                    "pending": status_counts.get("pending", 0),
                    "sending": status_counts.get("sending", 0),
                    "retrying": int(retrying or 0),
                    "failed": failed,
                    "exhausted": int(exhausted or 0),
                    "next_retry_at": next_retry_at,
                    "max_attempts": settings.max_attempts,
                    "affected_pending": int(retrying or 0),
                    "recent_successes": [success_event(row) for row in success_rows],
                },
                "flood": {
                    "active": flood_active,
                    "remaining_seconds": int(remaining) if flood_active else None,
                    "until": utc_iso(flood_until) if flood_active else None,
                    "last_observed_at": last_observed_at,
                    "last_observed_seconds": last_observed_seconds,
                    "label": flood_label,
                    "source": flood_source,
                },
                "catchup": {
                    "unreadable_sources": int(unreadable or 0),
                    "sources_with_errors": int(source_error_count or 0),
                    "last_failure_at": (
                        utc_iso(latest_source.updated_at) if latest_source is not None else None
                    ),
                    "code": catchup_kind,
                    "label": catchup_label,
                    "source": "database",
                },
                "recent": recent_events[:20],
                "process_local": True,
                "generated_at": utc_iso(now_dt),
            }
            counts[account.id] = {
                "sources": sources or 0,
                "routes": routes or 0,
                "pending": pending or 0,
                "unreadable_sources": unreadable or 0,
            }
        payload = []
        for account in accounts:
            runtime = runtimes.get(account.id)
            # Prefer the in-memory window: the database row is only written when the
            # flood starts, so the remaining seconds have to be computed live.
            remaining = runtime.throttled_for() if runtime is not None else 0.0
            if remaining <= 0 and account.flood_until is not None:
                remaining = max(0.0, (account.flood_until - now()).total_seconds())
            payload.append(
                {
                    "id": account.id,
                    "phone": account.phone,
                    "display_name": account.display_name,
                    "username": account.username,
                    "tg_user_id": account.tg_user_id,
                    "dc_id": account.dc_id,
                    "is_premium": bool(account.is_premium),
                    "premium_until": utc_iso(account.premium_until),
                    "max_upload_bytes": (
                        runtime.max_upload_bytes if runtime is not None else account.max_upload_bytes
                    ),
                    "status": account.status,
                    "paused": bool(account.paused),
                    "flood_until": utc_iso(account.flood_until),
                    "flood_remaining": int(remaining),
                    "last_error": (
                        health_by_account[account.id]["label"] if account.last_error else None
                    ),
                    "last_event_at": utc_iso(runtime.last_event_at if runtime is not None else None),
                    "last_heartbeat_at": utc_iso(runtime.last_heartbeat_at if runtime is not None else None),
                    "connected": bool(runtime and runtime._started),
                    # None until the first lookup. False explains why age-gated
                    # sources deliver nothing: Telegram hides their history.
                    "sensitive_enabled": runtime.sensitive_enabled if runtime is not None else None,
                    # What this account actually transfers with right now: a Premium
                    # account runs a much wider budget than a free one, and the
                    # numbers are learned at login, so show the live ones.
                    "transfer": (
                        {
                            "upload_streams": runtime.sender.upload_streams,
                            "download_streams": runtime.sender.download_streams,
                            "download_gate": runtime.sender.download_gate_size,
                            # Concurrency is per account too: a Premium account runs
                            # more sends and more comment threads than a free one.
                            "send_slots": runtime.send_slots,
                            "thread_slots": runtime.thread_slots,
                            # The pacer's live rate: it backs off whenever Telegram
                            # throttles and creeps back while the line is quiet, so
                            # this number says how much headroom the account found.
                            "download_rate": round(runtime.sender.download_pacer.rate, 1),
                            "upload_rate": round(runtime.sender.upload_governor.pacer.rate, 1),
                        }
                        if runtime is not None and runtime.sender is not None
                        else None
                    ),
                    **counts.get(account.id, {}),
                    "health": health_by_account.get(account.id),
                }
            )
        return payload


@router.post("/login/start", response_model=LoginStartOut)
async def login_start(
    payload: PhoneRequest,
    login: LoginManager = Depends(get_login),
    _user=Depends(current_user),
):
    try:
        return await login.start(payload.phone, force_sms=payload.force_sms)
    except LoginError as exc:
        raise _error(exc) from exc


@router.post("/login/verify-code", response_model=LoginStepOut)
async def login_verify_code(
    payload: CodeRequest,
    login: LoginManager = Depends(get_login),
    db: Database = Depends(get_db),
    box: SecretBox = Depends(get_box),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    try:
        result = await login.verify_code(payload.phone, payload.code)
    except LoginError as exc:
        raise _error(exc) from exc
    return await _complete_login(result, db, box, runtimes)


@router.post("/login/verify-password", response_model=LoginStepOut)
async def login_verify_password(
    payload: PasswordRequest,
    login: LoginManager = Depends(get_login),
    db: Database = Depends(get_db),
    box: SecretBox = Depends(get_box),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    try:
        result = await login.verify_password(payload.phone, payload.password)
    except LoginError as exc:
        raise _error(exc) from exc
    return await _complete_login(result, db, box, runtimes)


@router.post("/login/qr", response_model=QrLoginOut)
async def login_qr_start(login: LoginManager = Depends(get_login), _user=Depends(current_user)):
    """Start a QR login: returns the tg:// URL to render as a QR code."""
    try:
        return await login.start_qr()
    except LoginError as exc:
        raise _error(exc) from exc


@router.get("/login/qr/{login_id}", response_model=QrLoginOut)
async def login_qr_status(
    login_id: str,
    login: LoginManager = Depends(get_login),
    db: Database = Depends(get_db),
    box: SecretBox = Depends(get_box),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    try:
        state = await login.qr_status(login_id)
    except LoginError as exc:
        raise _error(exc) from exc
    claimed = login.claim_qr_result(login_id)
    if claimed is None:
        # Never leak the session string to the browser.
        return {**state, "account": None}
    return {**state, **(await _complete_login(claimed, db, box, runtimes))}


@router.post("/login/qr/{login_id}/password", response_model=QrLoginOut)
async def login_qr_password(
    login_id: str,
    payload: QrPasswordRequest,
    login: LoginManager = Depends(get_login),
    db: Database = Depends(get_db),
    box: SecretBox = Depends(get_box),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    try:
        state = await login.qr_password(login_id, payload.password)
    except LoginError as exc:
        raise _error(exc) from exc
    claimed = login.claim_qr_result(login_id)
    if claimed is None:
        return {**state, "account": None}
    return {**state, **(await _complete_login(claimed, db, box, runtimes))}


@router.delete("/login/qr/{login_id}", response_model=OkOut)
async def login_qr_cancel(login_id: str, login: LoginManager = Depends(get_login), _user=Depends(current_user)):
    await login.cancel_qr(login_id)
    return {"ok": True}


async def _complete_login(result: dict, db: Database, box: SecretBox, runtimes: RuntimeManager) -> dict:
    if result.get("status") != "authorized":
        return result
    account = await _persist(db, box, result)
    runtimes.spawn(runtimes.start_account(account.id, raise_on_error=False), name=f"start-account-{account.id}")
    return {
        "status": "authorized",
        "account": {
            "id": account.id,
            "phone": account.phone,
            "display_name": account.display_name,
            "username": account.username,
        },
    }


@router.post("/login/cancel", response_model=OkOut)
async def login_cancel(payload: PhoneRequest, login: LoginManager = Depends(get_login), _user=Depends(current_user)):
    await login.cancel(payload.phone)
    return {"ok": True}


@router.post("/{account_id}/reconnect", response_model=OkOut)
async def reconnect(
    account_id: int,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    async with db.read() as session:
        account = await session.get(Account, account_id)
    if account is None:
        raise HTTPException(status.HTTP_404_NOT_FOUND, "account not found")
    try:
        await runtimes.restart_account(account_id)
    except Exception as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return {"ok": True}


async def _set_paused(
    account_id: int, paused: bool, db: Database, runtimes: RuntimeManager
) -> dict:
    async with db.write() as session:
        account = await session.get(Account, account_id)
        if account is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "account not found")
        account.paused = paused
    runtime = runtimes.get(account_id)
    if runtime is not None:
        runtime.paused = paused
        if not paused:
            # Wake every worker of this account so a queue that was waiting on the
            # switch starts within a second instead of on the next two-second poll.
            for worker in list(runtime.workers.values()):
                worker.wake()
    log.info("account %s %s", account_id, "paused" if paused else "resumed")
    return {"ok": True, "paused": paused}


@router.post("/{account_id}/pause", response_model=AccountPauseOut)
async def pause_account(
    account_id: int,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Stop every worker of this account without touching its rules or sessions."""
    return await _set_paused(account_id, True, db, runtimes)


@router.post("/{account_id}/resume", response_model=AccountPauseOut)
async def resume_account(
    account_id: int,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    return await _set_paused(account_id, False, db, runtimes)


@router.post("/{account_id}/sensitive-content", response_model=SensitiveContentOut)
async def enable_sensitive_content(
    account_id: int,
    runtimes: RuntimeManager = Depends(get_runtimes),
    _user=Depends(current_user),
):
    """Turn on "sensitive content" and re-probe the sources that read nothing.

    Telegram can hide age-gated channels from an account with this switch off, and
    it is one of the few levers the API offers, so the UI offers it. It is not a
    proven fix: account 2 has the switch on and still has 24 sources that answer
    with nothing at all. The switch is account-wide and reversible from the app.
    """
    runtime = runtimes.get(account_id)
    if runtime is None or runtime.client is None:
        raise HTTPException(status.HTTP_409_CONFLICT, "account is not connected")
    try:
        result = await runtime.enable_sensitive()
    except Exception as exc:
        raise HTTPException(status.HTTP_400_BAD_REQUEST, str(exc)) from exc
    return {"ok": True, **result}


@router.delete("/{account_id}", response_model=OkOut)
async def delete_account(
    account_id: int,
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    await runtimes.stop_account(account_id)
    async with db.write() as session:
        account = await session.get(Account, account_id)
        if account is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "account not found")
        await session.delete(account)
    # Drop the temp files of this account; nobody else uses this directory.
    shutil.rmtree(settings.media_dir / str(account_id), ignore_errors=True)
    return {"ok": True}
