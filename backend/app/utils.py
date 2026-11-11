from __future__ import annotations

import hashlib
import re
from datetime import datetime, timedelta, timezone

_WS_RE = re.compile(r"\s+")


def now() -> datetime:
    """Naive UTC timestamp; SQLite has no timezone type, we keep everything in UTC."""
    return datetime.now(timezone.utc).replace(tzinfo=None)


def utc_iso(value: datetime | None) -> str | None:
    if value is None:
        return None
    return value.replace(tzinfo=timezone.utc).isoformat().replace("+00:00", "Z")


def ago(seconds: float) -> datetime:
    return now() - timedelta(seconds=seconds)


def normalize_text(text: str | None) -> str:
    if not text:
        return ""
    return _WS_RE.sub(" ", text).strip().lower()


def sha256_hex(*parts: object) -> str:
    h = hashlib.sha256()
    for part in parts:
        h.update(str(part).encode("utf-8", "replace"))
        h.update(b"\x1f")
    return h.hexdigest()


def human_bytes(num: int | None) -> str:
    if not num:
        return "0 B"
    units = ["B", "KB", "MB", "GB", "TB"]
    value = float(num)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024
    return f"{num} B"
