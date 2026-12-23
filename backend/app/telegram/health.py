"""Stable, non-sensitive account and delivery health labels.

The API must never echo raw Telegram exceptions, channel names, document ids or
message ids into an operator-facing health summary.  This module maps persisted
delivery errors and source errors to a small fixed vocabulary.
"""
from __future__ import annotations

import re
from datetime import datetime
from typing import Any

from app.utils import utc_iso

_ISSUES: tuple[tuple[tuple[str, ...], str, str], ...] = (
    (("FLOOD_WAIT", "FLOOD"), "rate_limit", "Telegram 限流"),
    (("SLOW_MODE",), "slow_mode", "目标频道慢速模式"),
    (("CHANNEL_PRIVATE", "CHANNEL_INVALID"), "channel_unavailable", "频道不可访问"),
    (("CHAT_WRITE_FORBIDDEN", "CHAT_ADMIN_REQUIRED"), "permission", "发帖权限不足"),
    (("SESSION_REVOKED", "SESSION_DUPLICATED"), "session", "登录状态失效"),
    (("NETWORK", "TIMEOUT"), "network", "网络错误"),
    (("FILTERED",), "filtered", "规则过滤"),
    (("PROTECTED",), "protected", "频道禁止转发"),
)

_ISSUE_BY_CODE = {code: (kind, label) for codes, kind, label in _ISSUES for code in codes}
_FLOOD_SECONDS = re.compile(r"(?:需等待|wait)\s*(\d+)\s*s", re.IGNORECASE)
_CODE_PREFIX = re.compile(r"^([A-Z][A-Z0-9_]{0,40}):\s*")

_TEXT_ISSUES: tuple[tuple[tuple[str, ...], str, str], ...] = (
    # Slow mode is a destination-level wait, not an account-wide FloodWait.
    (("慢速模式",), "slow_mode", "目标频道慢速模式"),
    (("限流", "需等待"), "rate_limit", "Telegram 限流"),
    (("频道不可访问", "已退出或被封"), "channel_unavailable", "频道不可访问"),
    (("没有该频道的发帖权限", "需要管理员权限", "权限不足"), "permission", "发帖权限不足"),
    (("登录状态", "会话在另一台主机", "重新登录"), "session", "登录状态失效"),
    (("网络错误", "连接超时"), "network", "网络错误"),
    (("禁止转发",), "protected", "频道禁止转发"),
)


def error_code(error: str | None) -> str:
    text = (error or "").strip()
    if not text:
        return "unknown"
    match = _CODE_PREFIX.match(text)
    if match:
        return match.group(1)
    return "unknown"


def _text_issue(error: str | None) -> tuple[str, str] | None:
    text = error or ""
    for needles, kind, label in _TEXT_ISSUES:
        if any(needle in text for needle in needles):
            return kind, label
    return None


def classify_delivery_error(error: str | None, *, status: str | None = None) -> tuple[str, str]:
    """Return (stable kind, Chinese label) for a persisted delivery error.

    A skipped row is a deliberate/administrative outcome, not a failed delivery.
    Without a recorded reason the honest label is "原因未知的跳过" rather than
    pretending it was filtered, protected, or a failure.
    """
    code = error_code(error)
    text = (error or "").strip()
    if status == "skipped":
        if code == "AD":
            return "ad_filtered", "广告规则拦截"
        if code == "FILTERED":
            return "filtered", "规则过滤"
        if code == "PROTECTED":
            return "protected", "频道禁止转发"
        if code == "SKIPPED":
            return "manual_skip", "手动跳过"
        if "source message no longer exists" in text or "source post and comments no longer exist" in text:
            return "source_gone", "来源消息已不存在"
        if not text:
            return "skipped_unknown", "原因未知的跳过"
        if code in _ISSUE_BY_CODE:
            return _ISSUE_BY_CODE[code]
        text_issue = _text_issue(text)
        if text_issue is not None:
            return text_issue
        return "skipped_unknown", "原因未知的跳过"
    if code in _ISSUE_BY_CODE:
        return _ISSUE_BY_CODE[code]
    text_issue = _text_issue(error)
    if text_issue is not None:
        return text_issue
    if code == "RPC_ERROR":
        return "telegram_error", "Telegram 请求失败"
    if code == "MEDIA_EMPTY":
        return "media_unavailable", "媒体已失效"
    if code == "FILE_REFERENCE_EXPIRED":
        return "media_unavailable", "媒体引用已过期"
    return "delivery_failed", "投递失败"


def flood_seconds(error: str | None) -> int | None:
    """Extract only the server-stated wait; never infer a countdown."""
    match = _FLOOD_SECONDS.search(error or "")
    if not match:
        return None
    try:
        seconds = int(match.group(1))
    except ValueError:
        return None
    return seconds if seconds >= 0 else None


def delivery_event(
    row: Any, *, now: datetime, category: str | None = None
) -> dict[str, Any] | None:
    """One compact, safe recent-event record.  No channel/message ids."""
    error = getattr(row, "error", None)
    status = str(getattr(row, "status", "") or "")
    attempts = int(getattr(row, "attempts", 0) or 0)
    next_attempt = getattr(row, "next_attempt_at", None)
    if not error:
        if status == "skipped":
            # A skip without a recorded reason: neither normal nor a failure.
            kind, label = "skipped_unknown", "原因未知的跳过"
            if category is None:
                category = "skipped_unknown"
        elif status == "pending" and attempts > 0:
            if next_attempt is None:
                kind, label = "retry_unknown", "重试时间未知"
            elif next_attempt > now:
                kind, label = "retry_waiting", "等待重试"
            else:
                kind, label = "retry_due", "已到期待重试"
            if category is None:
                category = kind
        else:
            return None
    else:
        kind, label = classify_delivery_error(error, status=status)
    next_retry = None
    if status == "pending" and next_attempt is not None and next_attempt > now:
        next_retry = utc_iso(next_attempt)
    return {
        "at": utc_iso(getattr(row, "updated_at", None)),
        "delivery_id": int(row.id),
        "kind": kind,
        "label": label,
        "category": category,
        "status": status,
        "attempts": attempts,
        "next_retry_at": next_retry,
        "flood_seconds": flood_seconds(error) if kind in {"rate_limit", "slow_mode"} else None,
    }


def source_issue(error: str | None) -> tuple[str, str]:
    code = error_code(error)
    if code in _ISSUE_BY_CODE:
        return _ISSUE_BY_CODE[code]
    if code == "CHANNEL_PRIVATE":
        return "channel_unavailable", "频道不可访问"
    if code == "CHAT_ADMIN_REQUIRED":
        return "permission", "权限不足"
    text_issue = _text_issue(error)
    if text_issue is not None:
        return text_issue
    return "catchup_failed", "读取失败"


def success_event(row: Any) -> dict[str, Any]:
    return {
        "at": utc_iso(getattr(row, "sent_at", None) or getattr(row, "updated_at", None)),
        "delivery_id": int(row.id),
        "kind": "success",
        "category": "success",
        "status": str(getattr(row, "status", "") or ""),
        "attempts": int(getattr(row, "attempts", 0) or 0),
    }
