"""Read the host storage maintenance snapshot without trusting it.

The host ops component (scripts/ops/storage_maintenance.py) writes a small,
already-sanitised JSON document after every applied run. The app only reads it:
bounded size, no symlinks, strict schema/version check, conservative staleness
and clock-skew handling. A missing or unreadable report is never treated as
zero usage.
"""
from __future__ import annotations

import errno
import json
import os
import stat
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

STATUS_SCHEMA = "tgcopy-storage-status-1"
MAX_BYTES = 64 * 1024
STALE_AFTER_SECONDS = 26 * 3600
FUTURE_SKEW_SECONDS = 300


def _result(
    state: str,
    message: str,
    *,
    generated_at: str | None = None,
    age_seconds: int | None = None,
    reasons: list[str] | None = None,
    partial_reasons: list[str] | None = None,
    raw: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "state": state,
        "message": message,
        "generated_at": generated_at,
        "age_seconds": age_seconds,
        "stale_after_seconds": STALE_AFTER_SECONDS,
        "reasons": reasons or [],
        "partial_reasons": partial_reasons or [],
        "raw": raw,
    }


def _parse_timestamp(value: Any) -> float | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc).timestamp()


def _string_list(value: Any, limit: int = 20) -> list[str]:
    if not isinstance(value, list):
        return []
    return [item for item in value if isinstance(item, str)][:limit]


def read_storage_status(data_dir: Path, *, now: float | None = None) -> dict[str, Any]:
    """Return a validated state plus the raw snapshot (whitelisted by the caller)."""
    override = os.environ.get("STORAGE_STATUS_PATH", "").strip()
    path = Path(override) if override else Path(data_dir) / "runtime" / "storage-status.json"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(path, flags)
    except FileNotFoundError:
        return _result("no_report", "尚无存储维护快照；定时维护尚未运行")
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM):
            return _result("permission", "当前进程无权读取存储状态快照")
        if exc.errno == errno.ELOOP:
            return _result("invalid", "存储状态快照不是普通文件")
        return _result("invalid", "存储状态快照暂时不可读取")
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            return _result("invalid", "存储状态快照不是普通文件")
        if st.st_size > MAX_BYTES:
            return _result("invalid", "存储状态快照超过大小限制")
        chunks: list[bytes] = []
        remaining = MAX_BYTES + 1
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
        raw_bytes = b"".join(chunks)
    except OSError:
        return _result("invalid", "存储状态快照暂时不可读取")
    finally:
        os.close(fd)
    if len(raw_bytes) > MAX_BYTES:
        return _result("invalid", "存储状态快照超过大小限制")
    try:
        raw = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return _result("invalid", "存储状态快照格式不正确")
    if not isinstance(raw, dict):
        return _result("invalid", "存储状态快照格式不正确")
    if raw.get("schema") != STATUS_SCHEMA:
        return _result("invalid", "存储状态快照版本不兼容")
    generated_raw = raw.get("generated_at")
    generated = _parse_timestamp(generated_raw)
    if generated is None:
        return _result("invalid", "存储状态快照时间无效")
    current = time.time() if now is None else now
    age = int(max(0.0, current - generated))
    reasons = _string_list(raw.get("reasons"))
    partial = _string_list(raw.get("partial_reasons"))
    status = raw.get("status")
    if status not in ("normal", "warn", "blocked"):
        return _result("invalid", "存储状态快照状态字段无效")
    if generated > current + FUTURE_SKEW_SECONDS:
        return _result(
            "stale",
            "快照时间晚于当前时间，主机时钟可能不一致",
            generated_at=generated_raw,
            age_seconds=0,
            reasons=reasons,
            partial_reasons=partial,
            raw=raw,
        )
    if age > STALE_AFTER_SECONDS:
        return _result(
            "stale",
            "快照已过期，定时维护可能未运行",
            generated_at=generated_raw,
            age_seconds=age,
            reasons=reasons,
            partial_reasons=partial,
            raw=raw,
        )
    messages = {
        "normal": "存储占用在预算内",
        "warn": "存储占用需要关注",
        "blocked": "存储门禁已阻断新的维护操作",
    }
    return _result(
        status,
        messages[status],
        generated_at=generated_raw,
        age_seconds=age,
        reasons=reasons,
        partial_reasons=partial,
        raw=raw,
    )
