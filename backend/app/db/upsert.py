"""Dialect-aware INSERT ... ON CONFLICT DO NOTHING helpers."""
from __future__ import annotations

from typing import Any

from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert


def insert_ignore(url: str, model, values: dict[str, Any]):
    """Build an INSERT .. ON CONFLICT DO NOTHING statement for either backend."""
    factory = sqlite_insert if url.startswith("sqlite") else pg_insert
    return factory(model).values(**values).on_conflict_do_nothing()
