"""In-memory ring buffer of recent log records for the diagnostics page.

The database used to have a `logs` table, but nothing ever wrote to it, so the
UI showed "no logs" forever. Shipping every line to SQLite would add a write per
log record on the hot path for a feature that only ever needs the last few
hundred lines, so keep them in memory instead.
"""
from __future__ import annotations

import logging
from collections import deque
from datetime import datetime, timezone
from typing import Any

from app.obs import logfilter
from app.utils import utc_iso

CAPACITY = 500


class RingBufferHandler(logging.Handler):
    """Keep the most recent records in memory, newest last."""

    def __init__(self, capacity: int = CAPACITY) -> None:
        super().__init__()
        self._records: deque[dict[str, Any]] = deque(maxlen=capacity)
        self._next_id = 1

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = record.getMessage()
        except Exception:  # a broken format string must not kill logging
            message = str(record.msg)
        if record.exc_info:
            message = f"{message}\n{logging.Formatter().formatException(record.exc_info)}"
        scope = record.name
        if scope.startswith("app."):
            scope = scope[4:]
        self._records.append(
            {
                "id": self._next_id,
                # now()/utc_iso() work on naive UTC datetimes; record.created is epoch.
                "ts": utc_iso(datetime.fromtimestamp(record.created, timezone.utc).replace(tzinfo=None)),
                "level": record.levelname,
                "scope": scope,
                "message": message[:4000],
            }
        )
        self._next_id += 1

    def records(self, limit: int = 100, level: str | None = None) -> list[dict[str, Any]]:
        items = list(self._records)
        if level:
            wanted = {item.strip().upper() for item in level.split(",") if item.strip()}
            if wanted:
                items = [item for item in items if item["level"] in wanted]
        return list(reversed(items[-limit:]))


_handler: RingBufferHandler | None = None


def install() -> RingBufferHandler:
    """Attach the buffer to the application logger exactly once."""
    global _handler
    if _handler is None:
        _handler = RingBufferHandler()
        _handler.setLevel(logging.INFO)
        logfilter.install(_handler)
        logging.getLogger().addHandler(_handler)
    return _handler


def handler() -> RingBufferHandler:
    return install()


def records(limit: int = 100, level: str | None = None) -> list[dict[str, Any]]:
    return install().records(limit=limit, level=level)
