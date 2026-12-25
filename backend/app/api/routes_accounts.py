"""Account login flow and account management."""
from __future__ import annotations

import logging
import shutil
from datetime import timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, func, literal, or_, select
from sqlalchemy.orm import selectinload

from app.api.deps import current_user, get_app_config, get_box, get_db, get_login, get_runtimes
from app.api.schemas import (
    AccountOut,
    AccountPauseOut,
    LoginStartOut,
    LoginStepOut,
    OkOut,
    QrLoginOut,
    SensitiveContentOut,
    SourceIssuePageOut,
)
from app.config import Settings
from app.db.models import Account, Delivery, Folder, FolderSource, Route, Source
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


# Delivery categories are ranked in SQL so the bounded window can never be filled
# by a backlog of skipped rows.  Lower priority number = shown first.
CATEGORY_PRIORITY: dict[str, int] = {
    "retry_due": 0,
    "retry_cooldown": 1,
    "retry_waiting": 2,
    "retry_unknown": 3,
    "failed_exhausted": 4,
    "failed_permanent": 5,
    "failed_history": 6,
    # A skip with no recorded reason is less explainable than a known rule or
    # protection skip, so it ranks ahead of them within the bounded window.
    "skipped_unknown": 7,
    "skipped_filtered": 8,
    "skipped_protected": 9,
    "skipped_source_gone": 10,
    "skipped_manual": 11,
    "other": 12,
}
CATEGORY_BY_PRIORITY = {priority: name for name, priority in CATEGORY_PRIORITY.items()}
_RETRY_CATEGORIES = ("retry_due", "retry_cooldown", "retry_waiting", "retry_unknown")


def _delivery_category_expr(now_dt, max_attempts: int):
    """Classify one delivery in SQL; the value is the display priority.

    The classification uses only persisted status/attempts/error/next_attempt_at.
    It deliberately separates a current retry from an old failed row and a rule
    skip from a skip whose reason was never recorded.
    """
    error = func.coalesce(Delivery.error, "")
    retrying = and_(Delivery.status == "pending", Delivery.attempts > 0)
    rate_or_slow = or_(
        error.like("FLOOD%"),
        error.like("SLOW_MODE%"),
        error.like("%限流%"),
        error.like("%慢速模式%"),
    )
    permanent = or_(
        error.like("SESSION_%"),
        error.like("CHANNEL_PRIVATE%"),
        error.like("CHANNEL_INVALID%"),
        error.like("CHAT_WRITE_FORBIDDEN%"),
        error.like("CHAT_ADMIN_REQUIRED%"),
        error.like("%登录状态已失效%"),
        error.like("%重新登录%"),
    )
    skipped = Delivery.status == "skipped"
    return case(
        (and_(retrying, Delivery.next_attempt_at.is_(None)), 3),
        (and_(retrying, Delivery.next_attempt_at <= now_dt), 0),
        (and_(retrying, rate_or_slow), 1),
        (retrying, 2),
        (and_(Delivery.status == "failed", Delivery.attempts >= max_attempts), 4),
        (and_(Delivery.status == "failed", permanent), 5),
        (Delivery.status == "failed", 6),
        (and_(skipped, or_(error.like("AD:%"), error.like("FILTERED:%"))), 8),
        (and_(skipped, error.like("PROTECTED:%")), 9),
        (
            and_(
                skipped,
                or_(
                    error.like("%source message no longer exists%"),
                    error.like("%source post and comments no longer exist%"),
                ),
            ),
            10,
        ),
        (and_(skipped, error.like("SKIPPED:%")), 11),
        (skipped, 7),
        else_=12,
    )


@router.get("", response_model=list[AccountOut])
async def list_accounts(
    db: Database = Depends(get_db),
    runtimes: RuntimeManager = Depends(get_runtimes),
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    now_dt = now()
    category = _delivery_category_expr(now_dt, settings.max_attempts)
    async with db.read() as session:
        accounts = (await session.scalars(select(Account).order_by(Account.id))).all()

        # One grouped query per dimension instead of ~12 queries per account: this
        # endpoint is consumed by the dashboard and navigation, so the cost must not
        # multiply by the number of logged-in accounts.
        source_agg = {
            int(row[0]): (int(row[1] or 0), int(row[2] or 0), int(row[3] or 0))
            for row in (
                await session.execute(
                    select(
                        Source.account_id,
                        func.count(Source.id),
                        func.sum(
                            case(
                                (and_(Source.unreadable.is_(True), Source.enabled.is_(True)), 1),
                                else_=0,
                            )
                        ),
                        func.sum(
                            case(
                                (and_(Source.enabled.is_(True), Source.last_error.is_not(None)), 1),
                                else_=0,
                            )
                        ),
                    ).group_by(Source.account_id)
                )
            ).all()
        }
        route_agg = {
            int(row[0]): int(row[1] or 0)
            for row in (
                await session.execute(
                    select(Route.account_id, func.count(Route.id)).group_by(Route.account_id)
                )
            ).all()
        }
        delivery_agg: dict[int, dict[str, Any]] = {}
        for account_id, status, priority, count, max_attempts_seen, min_next in (
            await session.execute(
                select(
                    Route.account_id,
                    Delivery.status,
                    category.label("category"),
                    func.count(Delivery.id),
                    func.max(Delivery.attempts),
                    func.min(Delivery.next_attempt_at),
                )
                .join(Route, Route.id == Delivery.route_id)
                .group_by(Route.account_id, Delivery.status, category)
            )
        ).all():
            bucket = delivery_agg.setdefault(
                int(account_id),
                {"status": {}, "category": {}, "min_next": {}, "max_attempts": 0},
            )
            status_name = str(status or "")
            bucket["status"][status_name] = bucket["status"].get(status_name, 0) + int(count or 0)
            category_name = CATEGORY_BY_PRIORITY.get(int(priority or 0), "other")
            bucket["category"][category_name] = bucket["category"].get(category_name, 0) + int(
                count or 0
            )
            bucket["max_attempts"] = max(bucket["max_attempts"], int(max_attempts_seen or 0))
            if min_next is not None:
                previous = bucket["min_next"].get(category_name)
                if previous is None or min_next < previous:
                    bucket["min_next"][category_name] = min_next

        # Bounded anomaly-first window per account: ORDER BY happens in SQL (category
        # priority, then newest event), so a 12k skipped backlog can never evict a
        # failed or retrying delivery from the 20-row window.
        recent_ranked = (
            select(
                Delivery.id.label("delivery_id"),
                Route.account_id.label("account_id"),
                category.label("category"),
                func.row_number()
                .over(
                    partition_by=Route.account_id,
                    order_by=(category.asc(), Delivery.updated_at.desc(), Delivery.id.desc()),
                )
                .label("rn"),
            )
            .join(Route, Route.id == Delivery.route_id)
            .where(
                or_(
                    and_(Delivery.status == "pending", Delivery.attempts > 0),
                    Delivery.status == "failed",
                    Delivery.status == "skipped",
                )
            )
            .subquery()
        )
        recent_rows = (
            await session.execute(
                select(Delivery, recent_ranked.c.account_id, recent_ranked.c.category)
                .join(recent_ranked, recent_ranked.c.delivery_id == Delivery.id)
                .where(recent_ranked.c.rn <= 20)
                .order_by(
                    recent_ranked.c.account_id,
                    recent_ranked.c.category,
                    Delivery.updated_at.desc(),
                    Delivery.id.desc(),
                )
            )
        ).all()

        success_ranked = (
            select(
                Delivery.id.label("delivery_id"),
                Route.account_id.label("account_id"),
                func.row_number()
                .over(
                    partition_by=Route.account_id,
                    order_by=(Delivery.sent_at.desc(), Delivery.id.desc()),
                )
                .label("rn"),
            )
            .join(Route, Route.id == Delivery.route_id)
            .where(Delivery.status == "sent")
            .subquery()
        )
        success_rows = (
            await session.execute(
                select(Delivery, success_ranked.c.account_id)
                .join(success_ranked, success_ranked.c.delivery_id == Delivery.id)
                .where(success_ranked.c.rn <= 3)
                .order_by(success_ranked.c.account_id, Delivery.sent_at.desc(), Delivery.id.desc())
            )
        ).all()

        # The latest rate-limit observation gets its own lookup: the newest 20 events
        # may be filled by newer skips, and slow mode is a destination-level wait, not
        # an account-wide FloodWait.  No row means unknown, never zero.
        flood_ranked = (
            select(
                Delivery.id.label("delivery_id"),
                Route.account_id.label("account_id"),
                func.row_number()
                .over(
                    partition_by=Route.account_id,
                    order_by=(Delivery.updated_at.desc(), Delivery.id.desc()),
                )
                .label("rn"),
            )
            .join(Route, Route.id == Delivery.route_id)
            .where(
                Delivery.status.in_(("pending", "failed", "skipped")),
                Delivery.error.is_not(None),
                or_(Delivery.error.like("FLOOD%"), Delivery.error.like("%限流%")),
            )
            .subquery()
        )
        flood_rows = (
            await session.execute(
                select(Delivery, flood_ranked.c.account_id)
                .join(flood_ranked, flood_ranked.c.delivery_id == Delivery.id)
                .where(flood_ranked.c.rn <= 1)
            )
        ).all()

        source_ranked = (
            select(
                Source.id.label("source_id"),
                Source.account_id.label("account_id"),
                func.row_number()
                .over(
                    partition_by=Source.account_id,
                    order_by=(Source.updated_at.desc(), Source.id.desc()),
                )
                .label("rn"),
            )
            .where(Source.enabled.is_(True), Source.last_error.is_not(None))
            .subquery()
        )
        latest_sources = (
            await session.scalars(
                select(Source)
                .join(source_ranked, source_ranked.c.source_id == Source.id)
                .where(source_ranked.c.rn <= 1)
            )
        ).all()

        recent_events: dict[int, list[dict[str, Any]]] = {}
        for row, account_id, priority in recent_rows:
            event = delivery_event(
                row,
                now=now_dt,
                category=CATEGORY_BY_PRIORITY.get(int(priority or 0), "other"),
            )
            if event is not None:
                recent_events.setdefault(int(account_id), []).append(event)
        success_events: dict[int, list[dict[str, Any]]] = {}
        for row, account_id in success_rows:
            success_events.setdefault(int(account_id), []).append(success_event(row))
        flood_events: dict[int, dict[str, Any]] = {}
        for row, account_id in flood_rows:
            event = delivery_event(row, now=now_dt)
            if event is not None:
                flood_events[int(account_id)] = event
        latest_source_by_account = {int(row.account_id): row for row in latest_sources}

        counts: dict[int, dict[str, int]] = {}
        health_by_account: dict[int, dict[str, Any]] = {}
        for account in accounts:
            source_count, unreadable_count, source_error_count = source_agg.get(
                account.id, (0, 0, 0)
            )
            routes = route_agg.get(account.id, 0)
            bucket = delivery_agg.get(
                account.id, {"status": {}, "category": {}, "min_next": {}, "max_attempts": 0}
            )
            status_counts = bucket["status"]
            category_counts = bucket["category"]
            min_next = bucket["min_next"]
            pending = status_counts.get("pending", 0)
            sending = status_counts.get("sending", 0)
            failed = status_counts.get("failed", 0)
            retrying = sum(category_counts.get(name, 0) for name in _RETRY_CATEGORIES)
            due = category_counts.get("retry_due", 0)
            waiting = category_counts.get("retry_waiting", 0)
            cooldown = category_counts.get("retry_cooldown", 0)
            unscheduled = category_counts.get("retry_unknown", 0)
            exhausted = category_counts.get("failed_exhausted", 0)
            permanent = category_counts.get("failed_permanent", 0)
            history_failed = category_counts.get("failed_history", 0)
            skipped_filtered = category_counts.get("skipped_filtered", 0)
            skipped_protected = category_counts.get("skipped_protected", 0)
            skipped_source_gone = category_counts.get("skipped_source_gone", 0)
            skipped_manual = category_counts.get("skipped_manual", 0)
            skipped_unknown = category_counts.get("skipped_unknown", 0)

            ready_since = min_next.get("retry_due")
            future_candidates = [
                value
                for key in ("retry_waiting", "retry_cooldown")
                if (value := min_next.get(key)) is not None and value > now_dt
            ]
            next_retry = min(future_candidates) if future_candidates else None
            if due:
                next_retry_state = "ready"
            elif waiting:
                next_retry_state = "scheduled"
            elif cooldown:
                next_retry_state = "cooldown"
            elif unscheduled:
                next_retry_state = "unknown"
            else:
                next_retry_state = "none"

            runtime = runtimes.get(account.id)
            runtime_until = getattr(runtime, "flood_until", None) if runtime is not None else None
            runtime_remaining = (
                max(0.0, float(runtime.throttled_for() or 0.0)) if runtime is not None else 0.0
            )
            db_until = account.flood_until
            db_remaining = (
                max(0.0, (db_until - now_dt).total_seconds()) if db_until is not None else 0.0
            )
            if runtime_remaining > 0 and runtime_remaining >= db_remaining:
                flood_active: bool | None = True
                flood_source = "runtime"
                flood_until = runtime_until
                remaining = runtime_remaining
            elif db_remaining > 0:
                flood_active = True
                flood_source = "database"
                flood_until = db_until
                remaining = db_remaining
            elif runtime is not None or runtime_until is not None or db_until is not None:
                flood_active = False
                flood_source = "none"
                flood_until = None
                remaining = 0.0
            else:
                flood_active = None
                flood_source = "none"
                flood_until = None
                remaining = 0.0
            if flood_active and flood_until is None:
                flood_until = now_dt + timedelta(seconds=int(remaining))

            latest_flood = flood_events.get(account.id)
            if latest_flood is not None:
                last_observed_at = latest_flood["at"]
                last_observed_seconds = latest_flood["flood_seconds"]
            else:
                last_observed_at = None
                last_observed_seconds = None
            if flood_active:
                flood_label = "当前限流冷却中"
            elif flood_active is None:
                flood_label = "当前限流状态未知"
            elif latest_flood is not None:
                flood_label = "最近观察到限流，当前无冷却记录"
            else:
                flood_label = "未观察到限流"

            if account.paused:
                health_state, health_label = "paused", "账号已暂停，队列不会投递"
            elif account.status in {"need_login", "banned"}:
                health_state, health_label = "blocked", "账号需要处理后才能恢复投递"
            elif flood_active:
                health_state, health_label = "cooldown", "限流冷却中，等待重试"
            elif retrying:
                health_state = "retrying"
                if due:
                    health_label = "存在已到期待重试的投递"
                elif cooldown:
                    health_label = "存在限流冷却中的投递"
                else:
                    health_label = "存在等待重试的投递"
            elif (unreadable_count or 0) or (source_error_count or 0):
                health_state, health_label = "degraded", "存在读取异常"
            else:
                health_state, health_label = "ok", "当前投递正常"

            latest_source = latest_source_by_account.get(account.id)
            catchup_kind, catchup_label = (
                source_issue(latest_source.last_error)
                if latest_source is not None
                else ("none", "未观察到读取失败")
            )
            history_label = (
                f"有 {failed} 条历史失败待处理" if failed else "无历史失败"
            )
            health_by_account[account.id] = {
                "state": health_state,
                "label": health_label,
                "delivery": {
                    "pending": pending,
                    "sending": sending,
                    "retrying": retrying,
                    "failed": failed,
                    "exhausted": exhausted,
                    "permanent": permanent,
                    "history_failed": history_failed,
                    "due": due,
                    "waiting": waiting,
                    "cooldown": cooldown,
                    "unscheduled": unscheduled,
                    "ready_since": utc_iso(ready_since) if ready_since is not None else None,
                    "next_retry_at": utc_iso(next_retry) if next_retry is not None else None,
                    "next_retry_state": next_retry_state,
                    "max_attempts": settings.max_attempts,
                    "affected_pending": retrying,
                    "recent_successes": success_events.get(account.id, []),
                    "skipped_filtered": skipped_filtered,
                    "skipped_protected": skipped_protected,
                    "skipped_source_gone": skipped_source_gone,
                    "skipped_manual": skipped_manual,
                    "skipped_unknown": skipped_unknown,
                },
                "history": {
                    "failed": failed,
                    "exhausted": exhausted,
                    "permanent": permanent,
                    "history_failed": history_failed,
                    "skipped_filtered": skipped_filtered,
                    "skipped_protected": skipped_protected,
                    "skipped_source_gone": skipped_source_gone,
                    "skipped_manual": skipped_manual,
                    "skipped_unknown": skipped_unknown,
                    "actionable": failed,
                    "label": history_label,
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
                    "unreadable_sources": unreadable_count,
                    "sources_with_errors": source_error_count,
                    "last_failure_at": (
                        utc_iso(latest_source.updated_at) if latest_source is not None else None
                    ),
                    "code": catchup_kind,
                    "label": catchup_label,
                    "source": "database",
                },
                "recent": recent_events.get(account.id, [])[:20],
                # Persisted rows plus the live in-memory window; do not label the
                # long-lived failed stock as process-local.
                "process_local": False,
                "generated_at": utc_iso(now_dt),
            }
            counts[account.id] = {
                "sources": source_count,
                "routes": routes,
                "pending": pending,
                "unreadable_sources": unreadable_count,
            }
        payload = []
        for account in accounts:
            runtime = runtimes.get(account.id)
            health = health_by_account[account.id]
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
                    "flood_remaining": int(health["flood"]["remaining_seconds"] or 0),
                    "last_error": health["label"] if account.last_error else None,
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
                    "health": health,
                }
            )
        return payload


def _escape_like(value: str) -> str:
    """Make user text literal inside an ILIKE pattern (ESCAPE '\\')."""
    return value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


SOURCE_ISSUE_SCHEMA = "tgcopy-source-issues-1"

# Same ordered classification as app.telegram.health.source_issue, expressed in
# SQL so the reason filter and pagination stay in the database. Rows are still
# classified by source_issue() itself; tests pin the two together.
def _source_error_reason_expr():
    err = func.trim(Source.last_error)
    colon = func.instr(err, ":")
    candidate = func.substr(err, 1, colon - 1)
    code = case(
        (
            and_(
                colon > 1,
                func.length(candidate) <= 41,
                candidate.op("NOT GLOB")("*[^A-Z0-9_]*"),
                func.substr(err, 1, 1).op("GLOB")("[A-Z]"),
            ),
            candidate,
        ),
        else_=literal("unknown"),
    )
    return case(
        (err.is_(None), literal("catchup_failed")),
        (err == "", literal("catchup_failed")),
        (code.in_(("FLOOD_WAIT", "FLOOD")), literal("rate_limit")),
        (code == "SLOW_MODE", literal("slow_mode")),
        (code.in_(("CHANNEL_PRIVATE", "CHANNEL_INVALID")), literal("channel_unavailable")),
        (code.in_(("CHAT_WRITE_FORBIDDEN", "CHAT_ADMIN_REQUIRED")), literal("permission")),
        (code.in_(("SESSION_REVOKED", "SESSION_DUPLICATED")), literal("session")),
        (code.in_(("NETWORK", "TIMEOUT")), literal("network")),
        (code == "FILTERED", literal("filtered")),
        (code == "PROTECTED", literal("protected")),
        (err.like("%慢速模式%"), literal("slow_mode")),
        (or_(err.like("%限流%"), err.like("%需等待%")), literal("rate_limit")),
        (or_(err.like("%频道不可访问%"), err.like("%已退出或被封%")), literal("channel_unavailable")),
        (
            or_(
                err.like("%没有该频道的发帖权限%"),
                err.like("%需要管理员权限%"),
                err.like("%权限不足%"),
            ),
            literal("permission"),
        ),
        (
            or_(err.like("%登录状态%"), err.like("%会话在另一台主机%"), err.like("%重新登录%")),
            literal("session"),
        ),
        (or_(err.like("%网络错误%"), err.like("%连接超时%")), literal("network")),
        (err.like("%禁止转发%"), literal("protected")),
        else_=literal("catchup_failed"),
    )


def _has_source_error():
    # Empty / whitespace-only text is not an error: the row classifier treats it
    # as "no last_error" and returns no error code for it.
    return and_(Source.last_error.is_not(None), func.trim(Source.last_error) != "")


def _source_issue_scope(category: str):
    has_issue = or_(Source.unreadable.is_(True), _has_source_error())
    if category == "active":
        return and_(Source.enabled.is_(True), has_issue)
    if category == "unreadable":
        return and_(Source.enabled.is_(True), Source.unreadable.is_(True))
    if category == "read_error":
        return and_(
            Source.enabled.is_(True),
            Source.unreadable.is_(False),
            _has_source_error(),
        )
    if category == "disabled":
        return and_(Source.enabled.is_(False), has_issue)
    return has_issue


def _source_issue_kind(source: Source) -> tuple[str, str]:
    if source.unreadable:
        return "unreadable", "频道历史不可读"
    if source.last_error:
        return source_issue(source.last_error)
    return "disabled", "已禁用"


def _source_read_state(source: Source) -> str:
    """Cursor-level read state; last_error is a separate axis (code/label)."""
    if not source.enabled:
        return "disabled"
    if source.unreadable:
        return "unreadable"
    if source.last_synced_at is None:
        return "unknown"
    if int(source.head_msg_id or 0) > int(source.last_msg_id or 0):
        return "behind"
    return "caught_up"


@router.get("/{account_id}/source-issues", response_model=SourceIssuePageOut)
async def list_source_issues(
    account_id: int,
    category: Literal["active", "unreadable", "read_error", "disabled", "all"] = "active",
    q: str = Query("", max_length=100),
    folder: int | None = None,
    reason: Literal[
        "unreadable",
        "rate_limit",
        "slow_mode",
        "channel_unavailable",
        "permission",
        "session",
        "network",
        "filtered",
        "protected",
        "catchup_failed",
    ]
    | None = None,
    limit: int = Query(25, ge=1, le=100),
    offset: int = Query(0, ge=0),
    db: Database = Depends(get_db),
    _user=Depends(current_user),
):
    """Bounded, read-only exception workbench for one account.

    The account list stays light: the UI only asks for this page when the
    operator opens the anomaly entry. Everything here is a database read in one
    session, so the summary, the filtered count and the page share a snapshot.
    No RPC, no worker wake-up, no Source mutation.
    """
    term = q.strip()
    async with db.read() as session:
        account = await session.get(Account, account_id)
        if account is None:
            raise HTTPException(status.HTTP_404_NOT_FOUND, "account not found")
        if folder is not None:
            folder_row = await session.get(Folder, folder)
            if folder_row is None or folder_row.account_id != account_id:
                raise HTTPException(status.HTTP_404_NOT_FOUND, "folder not found")

        filters = [Source.account_id == account_id, _source_issue_scope(category)]
        if folder is not None:
            filters.append(
                Source.id.in_(select(FolderSource.source_id).where(FolderSource.folder_id == folder))
            )
        if term:
            pattern = f"%{_escape_like(term)}%"
            filters.append(
                or_(
                    Source.title.ilike(pattern, escape="\\"),
                    Source.username.ilike(pattern, escape="\\"),
                )
            )
        if reason is not None:
            if reason == "unreadable":
                filters.append(Source.unreadable.is_(True))
            else:
                filters.append(and_(_has_source_error(), _source_error_reason_expr() == reason))

        total = int((await session.scalar(select(func.count(Source.id)).where(*filters))) or 0)
        sources = list(
            (
                await session.scalars(
                    select(Source)
                    .where(*filters)
                    .options(selectinload(Source.folders))
                    .order_by(Source.id.asc())
                    .limit(limit)
                    .offset(offset)
                )
            ).all()
        )

        # Account-wide, unfiltered counts for the tabs. The two health numbers
        # (sources_with_errors, unreadable_sources) use exactly the definitions
        # of GET /api/accounts so the entry point and this page cannot disagree.
        summary_row = (
            await session.execute(
                select(
                    func.count(Source.id),
                    func.sum(
                        case(
                            (and_(Source.enabled.is_(True), Source.unreadable.is_(True)), 1),
                            else_=0,
                        )
                    ),
                    func.sum(
                        case(
                            (
                                and_(
                                    Source.enabled.is_(True),
                                    Source.unreadable.is_(False),
                                    Source.last_error.is_not(None),
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    func.sum(
                        case(
                            (
                                and_(
                                    Source.enabled.is_(False),
                                    or_(Source.unreadable.is_(True), Source.last_error.is_not(None)),
                                ),
                                1,
                            ),
                            else_=0,
                        )
                    ),
                    func.sum(
                        case(
                            (and_(Source.enabled.is_(True), Source.last_error.is_not(None)), 1),
                            else_=0,
                        )
                    ),
                ).where(Source.account_id == account_id)
            )
        ).one()
        sources_total = int(summary_row[0] or 0)
        unreadable_count = int(summary_row[1] or 0)
        read_error_count = int(summary_row[2] or 0)
        disabled_count = int(summary_row[3] or 0)
        sources_with_errors = int(summary_row[4] or 0)

        # One query for the account's enabled routes. The relationships are
        # joined-eager on the model, so destination/folder titles cost nothing
        # per row. Resolution mirrors Ingestor.routes_for exactly: source routes
        # override folder routes per destination; a disabled route is not in play.
        routes = list(
            (
                await session.scalars(
                    select(Route)
                    .where(Route.account_id == account_id, Route.enabled.is_(True))
                    .order_by(Route.id.asc())
                )
            )
            .unique()
            .all()
        )
        direct_routes: dict[int, list[Route]] = {}
        folder_routes: dict[int, list[Route]] = {}
        for route in routes:
            if route.source_id is not None:
                direct_routes.setdefault(route.source_id, []).append(route)
            elif route.folder_id is not None:
                folder_routes.setdefault(route.folder_id, []).append(route)

        def effective_routes(source: Source) -> list[Route]:
            candidates = list(direct_routes.get(source.id, ()))
            for item in source.folders:
                candidates.extend(folder_routes.get(item.id, ()))
            candidates.sort(key=lambda route: (route.source_id is None, route.id))
            by_destination: dict[int, Route] = {}
            for route in candidates:
                current = by_destination.get(route.destination_id)
                if current is None or (current.source_id is None and route.source_id == source.id):
                    by_destination[route.destination_id] = route
            return list(by_destination.values())

        items = []
        for source in sources:
            error_code: str | None = None
            error_label: str | None = None
            if source.last_error:
                error_code, error_label = source_issue(source.last_error)
            kind, label = _source_issue_kind(source)
            block_code: str | None = None
            block_label: str | None = None
            if source.block_reason:
                block_code, block_label = source_issue(source.block_reason)
                if block_code == "catchup_failed":
                    # block_reason is Telegram's free-form restriction sentence,
                    # not a read error; classify it without echoing the text.
                    block_code, block_label = "restricted", "频道受限（原因未分类）"
            effective = effective_routes(source)
            rules_payload = []
            for route in effective[:3]:
                destination = route.destination
                rules_payload.append(
                    {
                        "id": route.id,
                        "mode": route.mode,
                        "scope": "source" if route.source_id is not None else "folder",
                        "folder_title": route.folder.title if route.folder is not None else None,
                        "destination_id": route.destination_id,
                        "destination_channel_id": int(destination.channel_id) if destination is not None else 0,
                        "destination_title": destination.title if destination is not None else "",
                        "destination_username": destination.username if destination is not None else None,
                    }
                )
            if not source.enabled:
                row_category = "disabled"
            elif source.unreadable:
                row_category = "unreadable"
            else:
                row_category = "read_error"
            items.append(
                {
                    "id": source.id,
                    "channel_id": source.channel_id,
                    "title": source.title,
                    "username": source.username,
                    "kind": source.kind,
                    "category": row_category,
                    "code": kind,
                    "label": label,
                    "error_code": error_code,
                    "error_label": error_label,
                    "enabled": bool(source.enabled),
                    "unreadable": bool(source.unreadable),
                    "can_read": bool(source.can_read),
                    "is_member": bool(source.is_member),
                    "block_code": block_code,
                    "block_label": block_label,
                    "record_updated_at": utc_iso(source.updated_at),
                    "last_synced_at": utc_iso(source.last_synced_at),
                    "last_msg_id": int(source.last_msg_id or 0),
                    "head_msg_id": int(source.head_msg_id or 0),
                    "lag": max(0, int(source.head_msg_id or 0) - int(source.last_msg_id or 0)),
                    "read_state": _source_read_state(source),
                    "folders": [
                        {"id": item.id, "folder_id": item.folder_id, "title": item.title}
                        for item in sorted(source.folders, key=lambda item: item.id)
                    ],
                    "rule_count": len(effective),
                    "rules": rules_payload,
                    "rules_truncated": len(effective) > 3,
                }
            )

        active_count = unreadable_count + read_error_count
        return {
            "schema_version": SOURCE_ISSUE_SCHEMA,
            "generated_at": utc_iso(now()),
            "account_id": account_id,
            "category": category,
            "q": term,
            "folder": folder,
            "reason": reason,
            "limit": limit,
            "offset": offset,
            "total": total,
            "has_more": offset + len(items) < total,
            "summary": {
                "sources_total": sources_total,
                "active": active_count,
                "unreadable": unreadable_count,
                "read_error": read_error_count,
                "disabled": disabled_count,
                "all": active_count + disabled_count,
                "sources_with_errors": sources_with_errors,
                "unreadable_sources": unreadable_count,
            },
            "items": items,
        }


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
