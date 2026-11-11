"""Database engine, session factory and the single-writer lock."""
from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from alembic import command
from alembic.config import Config
from sqlalchemy import event, inspect
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker, create_async_engine

from app.db.legacy import adopt_legacy_schema
from app.db.models import Base

log = logging.getLogger(__name__)

# Packaged next to this module so an installed wheel carries its own migration scripts.
MIGRATIONS_DIR = Path(__file__).resolve().parent / "migrations"


def _sync_url(url: str) -> str:
    """Alembic's env.py builds a synchronous engine; aiosqlite is async-only."""
    parsed = make_url(url)
    if parsed.drivername == "sqlite+aiosqlite":
        return parsed.set(drivername="sqlite").render_as_string(hide_password=False)
    return url


class Database:
    """Owns the engine and serialises writes.

    SQLite allows exactly one writer; with several delivery workers we would hit
    "database is locked" constantly, so every write transaction takes a process
    wide asyncio lock. Reads run concurrently in their own sessions.
    """

    def __init__(self, url: str) -> None:
        self.url = url
        self.engine: AsyncEngine = create_async_engine(url, future=True, pool_pre_ping=True)
        self._write_lock = asyncio.Lock()
        self.session_factory = async_sessionmaker(self.engine, expire_on_commit=False, autoflush=False)
        if url.startswith("sqlite"):
            self._install_sqlite_pragmas()

    def _install_sqlite_pragmas(self) -> None:
        @event.listens_for(self.engine.sync_engine, "connect")
        def _set_pragmas(dbapi_connection, _record):
            cursor = dbapi_connection.cursor()
            cursor.execute("PRAGMA journal_mode=WAL")
            cursor.execute("PRAGMA synchronous=NORMAL")
            cursor.execute("PRAGMA busy_timeout=10000")
            cursor.execute("PRAGMA foreign_keys=ON")
            cursor.close()

    async def migrate(self) -> None:
        """Bring the database to the latest Alembic revision, creating it when empty.

        A volume created before Alembic has the 0001 schema but no version row: replaying
        every CREATE TABLE would fail on the first existing table, so it is repaired once
        with the legacy helpers and stamped at 0001 instead. A fresh database runs the
        revisions normally, and an already-versioned one only applies what is pending.
        """
        tables = await self._table_names()
        # An empty alembic_version table (a failed upgrade, a restored dump) reads as
        # "no revision" too, so the decision uses the row, not the table's presence.
        if await self._revision() is None and tables & set(Base.metadata.tables):
            log.info("database: adopting a pre-Alembic schema at revision 0001")
            async with self.engine.begin() as conn:
                # create_all fills in tables a half-finished upgrade never created;
                # the legacy helpers then add the columns and indexes it skips.
                await conn.run_sync(Base.metadata.create_all)
                await conn.run_sync(adopt_legacy_schema)
            # SQLite only honours "PRAGMA foreign_keys" while no transaction is open, and
            # the driver starts one lazily at the first INSERT, not at BEGIN. The rss_feeds
            # rebuild above turns foreign keys off before that point and its "on" is a
            # silent no-op, so the pool must be discarded to get the pragmas back.
            await self.engine.dispose()
            await asyncio.to_thread(self._stamp_head)
        await asyncio.to_thread(self._upgrade_head)
        log.info("database schema at revision %s", await self._revision())

    async def _table_names(self) -> set[str]:
        async with self.engine.connect() as conn:
            return set(await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_table_names()))

    async def _revision(self) -> str | None:
        async with self.engine.connect() as conn:
            try:
                row = await conn.exec_driver_sql("SELECT version_num FROM alembic_version")
                return row.scalar()
            except Exception:  # the version table only disappears if the upgrade failed
                return None

    def _alembic_config(self) -> Config:
        config = Config()
        config.set_main_option("script_location", str(MIGRATIONS_DIR))
        config.set_main_option("sqlalchemy.url", _sync_url(self.url))
        return config

    def _stamp_head(self) -> None:
        command.stamp(self._alembic_config(), "head")

    def _upgrade_head(self) -> None:
        command.upgrade(self._alembic_config(), "head")

    async def close(self) -> None:
        await self.engine.dispose()

    @asynccontextmanager
    async def read(self) -> AsyncIterator[AsyncSession]:
        async with self.session_factory() as session:
            yield session

    @asynccontextmanager
    async def write(self) -> AsyncIterator[AsyncSession]:
        async with self._write_lock:
            async with self.session_factory() as session:
                try:
                    yield session
                    await session.commit()
                except Exception:
                    await session.rollback()
                    raise
