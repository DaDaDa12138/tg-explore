"""Safe read-only runtime snapshot for the Dashboard.

The host's qB monitor writes one small, whitelisted JSON file.  This endpoint
never shells out, reads an arbitrary path, or trusts the file blindly: it
bounds the read, checks the schema and timestamps, and reports unknown values
as null instead of inventing zeroes.
"""
from __future__ import annotations

import json
import os
import re
import stat
import time
from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends

from app.api.deps import current_user, get_app_config
from app.api.schemas import (
    RuntimeBudgetOut,
    RuntimeCapacityOut,
    RuntimeGuardOut,
    RuntimeLedgerOut,
    RuntimePipelineOut,
    RuntimeQbOut,
    RuntimeQueueItemOut,
    RuntimeQueueOut,
    RuntimeReviewItemOut,
    RuntimeReviewOut,
    RuntimeSourceOut,
    RuntimeSummaryDataOut,
    RuntimeSummaryOut,
)
from app.config import Settings

router = APIRouter(prefix="/api", tags=["runtime"])

MAX_BYTES = 64 * 1024
MAX_INT = 10**15
MAX_TIMESTAMP = 253_402_300_799
STALE_SECONDS = 15 * 60
FUTURE_SECONDS = 5 * 60
SCHEMA_VERSION = 1
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{1,24}$")
_SOURCE_REASONS = {
    "missing",
    "permission",
    "unreadable",
    "too-large",
    "invalid-json",
    "not-object",
    "future",
    "stale",
    "query-failed",
    "empty-result",
    "missing-root",
    "unreadable-root",
    "unreadable-entry",
    "unreadable-file",
    "unreadable-directory",
    "truncated",
    "symlink",
    "time-budget",
    "entry-budget",
    "payload-truncated",
}
_REVIEW_CATEGORIES = {
    "metadata_missing",
    "failed_other",
    "organize_failed",
    "processing",
    "unknown",
}
_REVIEW_TASK_STATES = {
    "metadata_missing",
    "failed_other",
    "organize_failed",
    "processing",
    "organize_done",
    "scrape_done_only",
    "ambiguous",
    "unknown",
    "none",
}
_REVIEW_TASK_EVIDENCE = {"task-chain", "code-only", "ambiguous", "none"}
_RECOVERY_CONDITIONS = {
    "requires-metadata-source",
    "requires-source-investigation",
    "requires-organize-diagnosis",
    "wait-for-task",
    "insufficient-evidence",
    "verify-source-cleanup",
}
_RECEIPT_STAGES = {"diagnosis"}
_REVIEW_STATUSES = {"fresh", "partial", "unavailable"}
_PHASES = {"downloading", "budget", "trial", "metadata", "waiting", "other"}
_WAIT_REASONS = {
    "budget-blocked",
    "eviction-pending",
    "downloading",
    "trial-no-progress",
    "active-no-progress",
    "metadata",
    "slot-waiting",
    "guard-waiting",
    "guard-blocked",
    "speed-unknown",
    "waiting",
    "start-pending",
    "eviction-confirmed",
    "eviction-eligible",
    "guard-slot",
    "guard-capacity",
    "guard-staged",
    "guard-cold",
    "guard-retry",
    "guard-protected",
    "guard-parked",
    "other",
}
_CAPACITY_REASONS = {
    "slot", "capacity", "staged", "cold", "retry", "protected", "parked", "blocked",
    "left-unknown",
    "capacity-unknown",
}

_QB_FIELDS = (
    "count",
    "active_content",
    "stalled",
    "active_meta",
    "waiting",
    "other",
    "zero_progress",
    "progress_unknown",
    "availability_zero",
    "availability_unknown",
    "downloaded_bytes",
    "delta_downloaded_bytes",
    "speed_bytes",
    "speed_elapsed_seconds",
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


def _iso(timestamp: int | None) -> str | None:
    if timestamp is None or timestamp < 0 or timestamp > MAX_TIMESTAMP:
        return None
    try:
        return datetime.fromtimestamp(timestamp, tz=timezone.utc).isoformat().replace("+00:00", "Z")
    except (OverflowError, OSError, ValueError):
        return None


def _integer(value: Any, *, allow_zero: bool = True) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    if value < 0 or value > MAX_INT or (not allow_zero and value == 0):
        return None
    return value


def _timestamp(value: Any, *, allow_zero: bool = True) -> int | None:
    stamp = _integer(value, allow_zero=allow_zero)
    if stamp is None or stamp > MAX_TIMESTAMP:
        return None
    return stamp


def _float(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    number = float(value)
    if number != number or number < 0 or number > 1_000_000:
        return None
    return number


def _text(value: Any, limit: int = 32) -> str | None:
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text or len(text) > limit or not re.fullmatch(r"[A-Za-z0-9_.:-]+", text):
        return None
    return text


def _section(raw: Any, fields: tuple[str, ...]) -> dict[str, int | None] | None:
    if not isinstance(raw, dict):
        return None
    return {name: _integer(raw.get(name)) for name in fields}


def _qb(raw: Any) -> RuntimeQbOut | None:
    if not isinstance(raw, dict):
        return None
    values = _section(raw, _QB_FIELDS)
    if values is None:
        return None
    return RuntimeQbOut(
        **values,
        speed_coverage=_float(raw.get("speed_coverage")),
    )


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
        remaining_bytes=_integer(raw.get("remaining_bytes")),
        blocked=blocked if isinstance(blocked, bool) else None,
        reason=reason if reason in {"daily-count", "daily-bytes"} else None,
    )


def _source(raw: Any) -> RuntimeSourceOut | None:
    if not isinstance(raw, dict):
        return None
    status = raw.get("status")
    if status not in {"fresh", "stale", "unavailable", "invalid", "partial"}:
        return None
    reason = raw.get("reason")
    return RuntimeSourceOut(
        status=status,
        as_of=_timestamp(raw.get("as_of"), allow_zero=False),
        age_seconds=_integer(raw.get("age_seconds")),
        reason=reason if reason in _SOURCE_REASONS else None,
    )


def _sources(raw: Any) -> tuple[dict[str, RuntimeSourceOut] | None, bool]:
    if not isinstance(raw, dict):
        return None, True
    parsed: dict[str, RuntimeSourceOut] = {}
    missing = False
    for name, value in list(raw.items())[:16]:
        if not isinstance(name, str) or not re.fullmatch(r"[a-z_]{1,24}", name):
            missing = True
            continue
        source = _source(value)
        if source is None:
            missing = True
        else:
            parsed[name] = source
    return (parsed or None), missing or not bool(parsed)


def _queue(raw: Any) -> tuple[RuntimeQueueOut | None, bool]:
    if not isinstance(raw, dict):
        return None, True
    items: list[RuntimeQueueItemOut] = []
    missing = False
    raw_items = raw.get("items")
    if not isinstance(raw_items, list):
        return None, True
    for value in raw_items[:20]:
        if not isinstance(value, dict):
            missing = True
            continue
        ident = value.get("id")
        if not isinstance(ident, str) or not _SAFE_ID.fullmatch(ident):
            missing = True
            continue
        phase = value.get("phase")
        reason = value.get("wait_reason")
        progress = _float(value.get("progress"))
        if progress is not None and progress > 1:
            progress = None
        availability = _float(value.get("availability"))
        items.append(
            RuntimeQueueItemOut(
                id=ident,
                state=_text(value.get("state")),
                phase=phase if phase in _PHASES else "other",
                wait_reason=reason if reason in _WAIT_REASONS else "other",
                progress=progress,
                left_bytes=_integer(value.get("left_bytes")),
                downloaded_bytes=_integer(value.get("downloaded_bytes")),
                speed_bytes=_integer(value.get("speed_bytes")),
                seeds=_integer(value.get("seeds")),
                availability=availability,
                probe_active_seconds=_integer(value.get("probe_active_seconds")),
                added_at=_timestamp(value.get("added_at"), allow_zero=False),
            )
        )
    total = _integer(raw.get("total"))
    shown = _integer(raw.get("shown"))
    if total is None or shown is None or shown > 20:
        missing = True
    return RuntimeQueueOut(total=total, shown=shown, items=items), missing


def _flag(value: dict[str, Any], name: str) -> bool | None:
    raw_value = value.get(name)
    return raw_value if isinstance(raw_value, bool) else None


def _review(raw: Any) -> tuple[RuntimeReviewOut | None, bool]:
    if not isinstance(raw, dict):
        return None, True
    status = raw.get("status")
    if status not in _REVIEW_STATUSES:
        return None, True
    missing = False
    categories: dict[str, int] | None = None
    raw_categories = raw.get("categories")
    if raw_categories is not None:
        if not isinstance(raw_categories, dict):
            missing = True
        else:
            categories = {}
            for key, value in list(raw_categories.items())[:8]:
                count = _integer(value)
                if key not in _REVIEW_CATEGORIES or count is None:
                    missing = True
                    continue
                categories[key] = count
    items: list[RuntimeReviewItemOut] = []
    raw_items = raw.get("items")
    if raw_items is not None:
        if not isinstance(raw_items, list):
            missing = True
        else:
            for value in raw_items[:20]:
                if not isinstance(value, dict):
                    missing = True
                    continue
                ident = value.get("id")
                category = value.get("category")
                if not isinstance(ident, str) or not _SAFE_ID.fullmatch(ident):
                    missing = True
                    continue
                chain_state = value.get("task_chain_state")
                if chain_state not in _REVIEW_TASK_STATES:
                    chain_state = None if chain_state is None else "none"
                evidence = value.get("task_evidence")
                if evidence not in _REVIEW_TASK_EVIDENCE:
                    evidence = None if evidence is None else "none"
                recovery_condition = value.get("recovery_condition")
                if recovery_condition not in _RECOVERY_CONDITIONS:
                    recovery_condition = None if recovery_condition is None else "insufficient-evidence"
                receipt_stage = value.get("receipt_stage")
                if receipt_stage not in _RECEIPT_STAGES:
                    receipt_stage = None if receipt_stage is None else "diagnosis"
                task_id = _integer(value.get("task_id"), allow_zero=False)
                task_root_id = _integer(value.get("task_root_id"), allow_zero=False)
                task_finished_at = _timestamp(value.get("task_finished_at"), allow_zero=False)
                items.append(
                    RuntimeReviewItemOut(
                        id=ident,
                        category=category if category in _REVIEW_CATEGORIES else "unknown",
                        files=_integer(value.get("files")),
                        logical_bytes=_integer(value.get("logical_bytes")),
                        wait_seconds=_integer(value.get("wait_seconds")),
                        identity_verified=_flag(value, "identity_verified"),
                        task_id=task_id,
                        task_type=_text(value.get("task_type"), 24),
                        task_status=_text(value.get("task_status"), 24),
                        task_finished_at=task_finished_at,
                        task_root_id=task_root_id,
                        task_chain_state=chain_state,
                        task_evidence=evidence,
                        recovery_available=_flag(value, "recovery_available"),
                        recovery_condition=recovery_condition,
                        extra_write_bytes=_integer(value.get("extra_write_bytes")),
                        source_retained=_flag(value, "source_retained"),
                        cleanup_confirmed=_flag(value, "cleanup_confirmed"),
                        receipt_stage=receipt_stage,
                    )
                )
    count = _integer(raw.get("count"))
    shown = _integer(raw.get("shown"))
    if count is None or shown is None or shown > 20:
        missing = True
    physical_status = raw.get("physical_status")
    return (
        RuntimeReviewOut(
            status=status,
            as_of=_timestamp(raw.get("as_of"), allow_zero=False),
            count=count,
            shown=shown,
            media_files=_integer(raw.get("media_files")),
            logical_bytes=_integer(raw.get("logical_bytes")),
            logical_bytes_complete=(
                raw.get("logical_bytes_complete")
                if isinstance(raw.get("logical_bytes_complete"), bool)
                else None
            ),
            complete=raw.get("complete") if isinstance(raw.get("complete"), bool) else None,
            exclusive_bytes=_integer(raw.get("exclusive_bytes")),
            physical_status=physical_status if physical_status in {"unknown", "known"} else "unknown",
            categories=categories,
            oldest_wait_seconds=_integer(raw.get("oldest_wait_seconds")),
            items=items,
        ),
        missing,
    )


def _capacity(raw: Any) -> tuple[RuntimeCapacityOut | None, bool]:
    if not isinstance(raw, dict):
        return None, True
    reasons: dict[str, int] | None = None
    raw_reasons = raw.get("blocked_reasons")
    missing = False
    if raw_reasons is not None:
        if not isinstance(raw_reasons, dict):
            missing = True
        else:
            reasons = {}
            for key, value in list(raw_reasons.items())[:16]:
                count = _integer(value)
                if key not in _CAPACITY_REASONS or count is None:
                    missing = True
                    continue
                reasons[key] = count
    values = {
        key: _integer(raw.get(key))
        for key in (
            "free_bytes",
            "room_bytes",
            "reserve_bytes",
            "staged_bytes",
            "slots",
            "active",
            "candidate_count",
            "capacity_fit_count",
            "startable_count",
            "smallest_left_bytes",
            "gap_bytes",
        )
    }
    if any(value is None for value in values.values()):
        missing = True
    return (
        RuntimeCapacityOut(
            as_of=_timestamp(raw.get("as_of"), allow_zero=False),
            blocked_reasons=reasons,
            **values,
        ),
        missing,
    )


def _read_bounded(path: Any) -> tuple[str, bytes | None]:
    """Read at most MAX_BYTES+1 from a regular, non-symlink file."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return "unavailable", None
    except OSError:
        return "unavailable", None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return "unavailable", None
        chunks: list[bytes] = []
        remaining = MAX_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        return "ok", b"".join(chunks)
    except OSError:
        return "unavailable", None
    finally:
        os.close(fd)


def _snapshot(settings: Settings) -> tuple[str, int | None, str | None, dict[str, Any] | None]:
    path = settings.data_dir / "runtime" / "summary.json"
    read_status, raw_bytes = _read_bounded(path)
    if read_status == "unavailable":
        return "unavailable", None, "尚未生成下载运行快照", None
    if raw_bytes is None:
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
    generated = _timestamp(raw.get("generated_at"), allow_zero=False)
    if generated is None:
        return "invalid", None, "运行摘要时间无效", None
    current = int(time.time())
    if generated > current + FUTURE_SECONDS:
        return "invalid", generated, "运行摘要时间晚于当前时间", None
    age = max(0, current - generated)

    qb = _qb(raw.get("qb"))
    guard = _section(raw.get("guard"), _GUARD_FIELDS)
    budget = _budget(raw.get("budget"))
    pipeline = _section(raw.get("pipeline"), _PIPELINE_FIELDS)
    ledger = _section(raw.get("event_ledger"), _LEDGER_FIELDS)
    sources, sources_missing = _sources(raw.get("sources"))
    queue, queue_missing = _queue(raw.get("queue"))
    review, review_missing = _review(raw.get("review"))
    capacity, capacity_missing = _capacity(raw.get("capacity"))
    if not any(
        section is not None for section in (qb, guard, budget, pipeline, ledger, review, capacity)
    ):
        return "invalid", generated, "运行摘要缺少有效数据", None

    data = RuntimeSummaryDataOut(
        qb=qb,
        guard=RuntimeGuardOut(**guard) if guard is not None else None,
        budget=budget,
        pipeline=RuntimePipelineOut(**pipeline) if pipeline is not None else None,
        event_ledger=RuntimeLedgerOut(**ledger) if ledger is not None else None,
        sources=sources,
        queue=queue,
        review=review,
        capacity=capacity,
    )
    missing = sources_missing or queue_missing or review_missing or capacity_missing
    missing = missing or any(
        value is None
        for section in (guard, pipeline, ledger)
        if section is not None
        for value in section.values()
    ) or (qb is not None and any(value is None for value in qb.model_dump().values()))
    missing = missing or (
        budget is not None
        and any(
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
        )
    )
    message = "部分字段缺失，已显示为未知" if missing else None
    status = "stale" if age > STALE_SECONDS else "fresh"
    if sources is not None:
        if any(source.status == "invalid" for source in sources.values()):
            status = "invalid"
            source_message = "部分数据源无效，已显示为未知"
            message = f"{message}；{source_message}" if message else source_message
        elif any(source.status != "fresh" for source in sources.values()) and status == "fresh":
            status = "stale"
            source_message = "部分数据源已过期或不可用"
            message = f"{message}；{source_message}" if message else source_message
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
        generated_at=_iso(generated),
        age_seconds=max(0, current - generated) if generated is not None else None,
        message=message,
        data=RuntimeSummaryDataOut(**data) if data is not None else None,
    )
