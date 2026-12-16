"""Safe read-only runtime snapshot for the Dashboard.

The host's qB monitor writes one small, whitelisted JSON file.  This endpoint
never shells out, reads an arbitrary path, or trusts the file blindly: it
bounds the read, checks the schema and timestamps, and reports unknown values
as null instead of inventing zeroes.
"""
from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends

from app.api.deps import current_user, get_app_config
from app.api.schemas import (
    RuntimeBudgetOut,
    RuntimeGuardOut,
    RuntimeLedgerOut,
    RuntimePipelineOut,
    RuntimeQbOut,
    RuntimeSummaryDataOut,
    RuntimeSummaryOut,
)
from app.config import Settings

router = APIRouter(prefix="/api", tags=["runtime"])

MAX_BYTES = 64 * 1024
STALE_SECONDS = 15 * 60
FUTURE_SECONDS = 5 * 60
SCHEMA_VERSION = 1

_QB_FIELDS = (
    "count",
    "active_content",
    "stalled",
    "active_meta",
    "waiting",
    "zero_progress",
    "availability_zero",
    "downloaded_bytes",
    "delta_downloaded_bytes",
    "speed_bytes",
    "total_size_bytes",
)
_GUARD_FIELDS = (
    "free_bytes",
    "room_bytes",
    "reserve_bytes",
    "staged_bytes",
    "active",
    "waiting",
    "blocked",
    "torrents",
)
_PIPELINE_FIELDS = ("jobs_24h", "sent_24h", "failed_24h")
_LEDGER_FIELDS = ("handoff_committed_24h", "coverage_start")


def _iso(timestamp: int) -> str:
    return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat().replace("+00:00", "Z")


def _integer(value: Any, *, allow_zero: bool = True) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0 or (not allow_zero and value == 0):
        return None
    return value


def _section(raw: Any, fields: tuple[str, ...]) -> dict[str, int | None] | None:
    if not isinstance(raw, dict):
        return None
    return {name: _integer(raw.get(name)) for name in fields}


def _budget(raw: Any) -> RuntimeBudgetOut | None:
    if not isinstance(raw, dict):
        return None
    enabled = raw.get("enabled")
    blocked = raw.get("blocked")
    reason = raw.get("reason")
    return RuntimeBudgetOut(
        enabled=enabled if isinstance(enabled, bool) else None,
        max_day=_integer(raw.get("max_day")),
        used_count=_integer(raw.get("used_count")),
        max_bytes=_integer(raw.get("max_bytes")),
        used_bytes=_integer(raw.get("used_bytes")),
        pending_bytes=_integer(raw.get("pending_bytes")),
        blocked=blocked if isinstance(blocked, bool) else None,
        reason=reason if isinstance(reason, str) and reason in {"daily-count", "daily-bytes"} else None,
    )


def _snapshot(settings: Settings) -> tuple[str, int | None, str | None, dict[str, Any] | None]:
    path = settings.data_dir / "runtime" / "summary.json"
    try:
        size = path.stat().st_size
        if size > MAX_BYTES:
            return "invalid", None, "运行摘要超过大小限制", None
        raw_bytes = path.read_bytes()
    except FileNotFoundError:
        return "unavailable", None, "尚未生成下载运行快照", None
    except OSError:
        return "unavailable", None, "运行摘要暂时不可读取", None
    if len(raw_bytes) > MAX_BYTES:
        return "invalid", None, "运行摘要超过大小限制", None
    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return "invalid", None, "运行摘要格式不正确", None
    if not isinstance(raw, dict):
        return "invalid", None, "运行摘要格式不正确", None
    if raw.get("schema_version") != SCHEMA_VERSION:
        return "invalid", None, "运行摘要版本不兼容", None
    generated = _integer(raw.get("generated_at"), allow_zero=False)
    if generated is None:
        return "invalid", None, "运行摘要时间无效", None
    current = int(time.time())
    if generated > current + FUTURE_SECONDS:
        return "invalid", generated, "运行摘要时间晚于当前时间", None
    age = max(0, current - generated)

    qb = _section(raw.get("qb"), _QB_FIELDS)
    guard = _section(raw.get("guard"), _GUARD_FIELDS)
    budget = _budget(raw.get("budget"))
    pipeline = _section(raw.get("pipeline"), _PIPELINE_FIELDS)
    ledger = _section(raw.get("event_ledger"), _LEDGER_FIELDS)
    if not any(section is not None for section in (qb, guard, budget, pipeline, ledger)):
        return "invalid", generated, "运行摘要缺少有效数据", None

    data = RuntimeSummaryDataOut(
        qb=RuntimeQbOut(**qb) if qb is not None else None,
        guard=RuntimeGuardOut(**guard) if guard is not None else None,
        budget=budget,
        pipeline=RuntimePipelineOut(**pipeline) if pipeline is not None else None,
        event_ledger=RuntimeLedgerOut(**ledger) if ledger is not None else None,
    )
    status = "stale" if age > STALE_SECONDS else "fresh"
    missing = any(
        value is None
        for section in (qb, guard, pipeline, ledger)
        if section is not None
        for value in section.values()
    ) or any(
        value is None
        for value in (
            budget.enabled,
            budget.max_day,
            budget.used_count,
            budget.max_bytes,
            budget.used_bytes,
            budget.pending_bytes,
            budget.blocked,
        )
        if budget is not None
    )
    message = "部分字段缺失，已显示为未知" if missing else None
    return status, generated, message, data.model_dump()


@router.get("/runtime-summary", response_model=RuntimeSummaryOut)
async def runtime_summary(
    settings: Settings = Depends(get_app_config),
    _user=Depends(current_user),
):
    status, generated, message, data = _snapshot(settings)
    current = int(time.time())
    return RuntimeSummaryOut(
        status=status,
        generated_at=_iso(generated) if generated is not None else None,
        age_seconds=max(0, current - generated) if generated is not None else None,
        message=message,
        data=RuntimeSummaryDataOut(**data) if data is not None else None,
    )
