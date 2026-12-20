"""Alembic owns the schema: fresh builds, legacy adoption and rollback.

Revision 0001 is both the schema a fresh install gets and the one every existing /data
volume already has. The second half is the delicate part: replaying CREATE TABLE on an
occupied database would fail, so a pre-Alembic volume is repaired once and stamped.
"""
from __future__ import annotations

import asyncio
import sqlite3

from alembic import command
from app.db.models import Account, AdminUser, Base
from app.db.session import Database
from app.utils import now
from sqlalchemy import inspect, select
from sqlalchemy.ext.asyncio import create_async_engine


async def _tables(database: Database) -> set[str]:
    async with database.engine.connect() as conn:
        return set(await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_table_names()))


async def _revision(database: Database) -> str | None:
    async with database.engine.connect() as conn:
        row = await conn.exec_driver_sql("SELECT version_num FROM alembic_version")
        return row.scalar()


def _snapshot(path) -> dict[str, dict]:
    """Columns, foreign keys and indexes of every application table, for comparison."""
    con = sqlite3.connect(path)
    try:
        tables = [
            row[0]
            for row in con.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
                " AND name NOT LIKE 'sqlite_%' AND name != 'alembic_version' ORDER BY name"
            )
        ]
        snapshot = {}
        for table in tables:
            indexes = []
            for row in con.execute(f'PRAGMA index_list("{table}")'):
                name = row[1]
                # Column position is not part of the contract: ALTER appends a
                # column at a different cid than create_all does.
                indexes.append(
                    (
                        name,
                        row[2],
                        row[3],
                        tuple(r[2] for r in con.execute(f'PRAGMA index_info("{name}")')),
                    )
                )
            snapshot[table] = {
                # Order is not part of the contract: a later ALTER appends columns
                # while create_all follows declaration order. Names, types, defaults
                # and nullability are what must agree.
                "columns": sorted(
                    (row[1],) + tuple(row[2:])
                    for row in con.execute(f'PRAGMA table_info("{table}")')
                ),
                # Sort on the constraint itself: the leading id reflects declaration
                # order, which differs between create_all and a migration.
                "foreign_keys": sorted(
                    tuple(row)[2:] for row in con.execute(f'PRAGMA foreign_key_list("{table}")')
                ),
                "indexes": sorted(indexes),
            }
        return snapshot
    finally:
        con.close()


async def test_a_fresh_database_is_created_by_the_initial_revision(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path}/fresh.db")
    try:
        await database.migrate()
        assert await _revision(database) == "0019"
        assert set(Base.metadata.tables) <= await _tables(database)
    finally:
        await database.close()


async def test_a_pre_alembic_database_keeps_its_rows_and_is_stamped(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path}/legacy.db")
    try:
        # The shape of a volume created before Alembic: all tables, no version row, and
        # one column that only a later release introduced.
        async with database.engine.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
        async with database.write() as session:
            session.add(AdminUser(username="admin", password_hash="x", last_login_at=now()))
        async with database.engine.begin() as conn:
            await conn.exec_driver_sql("ALTER TABLE admin_users DROP COLUMN session_version")

        await database.migrate()

        assert await _revision(database) == "0019"
        async with database.read() as session:
            user = (await session.scalars(select(AdminUser))).one()
        assert user.username == "admin"
        # The repair ran before the stamp, so the old row got the column and its default.
        assert user.session_version == 0
    finally:
        await database.close()


async def test_restarting_does_not_replay_the_initial_revision(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path}/restart.db")
    try:
        await database.migrate()
        async with database.write() as session:
            session.add(Account(phone="+100"))
        await database.migrate()
        async with database.read() as session:
            assert len((await session.scalars(select(Account))).all()) == 1
        assert await _revision(database) == "0019"
    finally:
        await database.close()


async def test_the_initial_revision_can_be_rolled_back(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path}/rollback.db")
    try:
        await database.migrate()
        await asyncio.to_thread(command.downgrade, database._alembic_config(), "base")
        assert set(Base.metadata.tables).isdisjoint(await _tables(database))
        await database.migrate()
        assert set(Base.metadata.tables) <= await _tables(database)
        assert await _revision(database) == "0019"
    finally:
        await database.close()


async def test_the_initial_revision_matches_the_models(tmp_path):
    migrated = Database(f"sqlite+aiosqlite:///{tmp_path}/migrated.db")
    try:
        await migrated.migrate()
    finally:
        await migrated.close()

    models = create_async_engine(f"sqlite+aiosqlite:///{tmp_path}/models.db")
    try:
        async with models.begin() as conn:
            await conn.run_sync(Base.metadata.create_all)
    finally:
        await models.dispose()

    # Autogenerate only proves what it saw at generation time; this catches a model that
    # is added later without a revision, which would otherwise fail in production only.
    assert _snapshot(tmp_path / "migrated.db") == _snapshot(tmp_path / "models.db")


async def test_0014_preserves_0013_rows_and_rolls_back(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path}/upgrade0014.db")
    try:
        await database.migrate()
        await asyncio.to_thread(command.downgrade, database._alembic_config(), "0013")
        assert await _revision(database) == "0013"
        async with database.engine.begin() as conn:
            await conn.exec_driver_sql(
                "INSERT INTO accounts (phone, status, created_at, updated_at)"
                " VALUES ('+100001', 'offline', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
            await conn.exec_driver_sql(
                "INSERT INTO libraries (name, account_id, channel_id, created_at, updated_at)"
                " VALUES ('Legacy', 1, 777001, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
            await conn.exec_driver_sql(
                "INSERT INTO library_files (library_id, rel_path, name, created_at, updated_at)"
                " VALUES (1, 'legacy.mkv', 'legacy.mkv', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )

        await database.migrate()
        assert await _revision(database) == "0019"
        async with database.engine.connect() as conn:
            row = (
                await conn.exec_driver_sql(
                    "SELECT hash_provenance, version_uuid, cleanup_state FROM library_files"
                )
            ).one()
        assert tuple(row) == ("legacy_unknown", "", "retained")
        tables = await _tables(database)
        assert {"library_file_versions", "library_manifest_generations", "library_source_cleanups"} <= tables

        await asyncio.to_thread(command.downgrade, database._alembic_config(), "0013")
        assert await _revision(database) == "0013"
        assert not ({"library_file_versions", "library_manifest_generations", "library_source_cleanups"} & await _tables(database))
        async with database.engine.connect() as conn:
            count = (await conn.exec_driver_sql("SELECT count(*) FROM library_files")).scalar()
        assert count == 1

        await database.migrate()
        assert await _revision(database) == "0019"
    finally:
        await database.close()


async def test_0015_backfills_version_parts_and_rolls_back(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path}/upgrade0015.db")
    try:
        await database.migrate()
        await asyncio.to_thread(command.downgrade, database._alembic_config(), "0014")
        assert await _revision(database) == "0014"
        async with database.engine.begin() as conn:
            await conn.exec_driver_sql(
                "INSERT INTO accounts (phone, status, created_at, updated_at)"
                " VALUES ('+100002', 'offline', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
            await conn.exec_driver_sql(
                "INSERT INTO libraries (name, account_id, channel_id, created_at, updated_at)"
                " VALUES ('Legacy', 1, 777002, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
            await conn.exec_driver_sql(
                "INSERT INTO library_jobs (library_id, kind, status, created_at, updated_at)"
                " VALUES (1, 'upload', 'done', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
            await conn.exec_driver_sql(
                "INSERT INTO library_files (library_id, job_id, rel_path, name, size, mtime_ns,"
                " status, version_uuid, created_at, updated_at)"
                " VALUES (1, 1, 'a.mkv', 'a.mkv', 10, 1, 'done', 'v1', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
            await conn.exec_driver_sql(
                "INSERT INTO library_parts (file_id, idx, offset, length, created_at, updated_at)"
                " VALUES (1, 0, 0, 10, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )

        await database.migrate()
        assert await _revision(database) == "0019"
        async with database.engine.connect() as conn:
            part = (
                await conn.exec_driver_sql(
                    "SELECT version_uuid, offset, length FROM library_parts WHERE file_id = 1"
                )
            ).one()
        assert tuple(part) == ("v1", 0, 10)
        assert "library_manifest_events" in await _tables(database)
        async with database.engine.connect() as conn:
            unique_columns = set()
            for row in await conn.exec_driver_sql('PRAGMA index_list("library_parts")'):
                if int(row[2]) == 1:
                    cols = tuple(
                        item[2]
                        for item in await conn.exec_driver_sql(
                            f'PRAGMA index_info("{row[1]}")'
                        )
                    )
                    unique_columns.add(cols)
        assert ("file_id", "version_uuid", "idx") in unique_columns

        await asyncio.to_thread(command.downgrade, database._alembic_config(), "0014")
        assert await _revision(database) == "0014"
        async with database.engine.connect() as conn:
            unique_columns = set()
            for row in await conn.exec_driver_sql('PRAGMA index_list("library_parts")'):
                if int(row[2]) == 1:
                    cols = tuple(
                        item[2]
                        for item in await conn.exec_driver_sql(
                            f'PRAGMA index_info("{row[1]}")'
                        )
                    )
                    unique_columns.add(cols)
        assert ("file_id", "idx") in unique_columns
        assert "library_manifest_events" not in await _tables(database)
        async with database.engine.connect() as conn:
            count = (await conn.exec_driver_sql("SELECT count(*) FROM library_parts")).scalar()
        assert count == 1

        await database.migrate()
        assert await _revision(database) == "0019"
    finally:
        await database.close()


async def test_0016_creates_quarantine_intents_and_rolls_back(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path}/upgrade0016.db")
    try:
        await database.migrate()
        assert await _revision(database) == "0019"
        assert "library_quarantine_intents" in await _tables(database)
        async with database.engine.begin() as conn:
            await conn.exec_driver_sql(
                "INSERT INTO library_quarantine_intents"
                " (attempt_id, state, outcome, detail, manifest_generation,"
                "  source_size, source_mtime_ns, source_ino, source_dev, source_ctime_ns,"
                "  created_at, updated_at)"
                " VALUES ('a1', 'pending', '', '', 0, 1, 1, 1, 1, 1,"
                "  CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
        await asyncio.to_thread(command.downgrade, database._alembic_config(), "0015")
        assert await _revision(database) == "0015"
        assert "library_quarantine_intents" not in await _tables(database)
        await database.migrate()
        assert await _revision(database) == "0019"
    finally:
        await database.close()


async def _index_names(database: Database, table: str) -> set[str]:
    async with database.engine.connect() as conn:
        rows = await conn.exec_driver_sql(f'PRAGMA index_list("{table}")')
        return {row[1] for row in rows}


async def _columns(database: Database, table: str) -> set[str]:
    async with database.engine.connect() as conn:
        rows = await conn.exec_driver_sql(f'PRAGMA table_info("{table}")')
        return {row[1] for row in rows}


async def test_0017_creates_archive_reviews_and_rolls_back(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path}/upgrade0017.db")
    try:
        await database.migrate()
        assert await _revision(database) == "0019"
        tables = await _tables(database)
        assert "library_archive_reviews" in tables
        assert "library_archive_review_events" in tables
        columns = await _columns(database, "library_quarantine_intents")
        assert {"retry_count", "next_retry_at", "last_error"} <= set(columns)
        await asyncio.to_thread(command.downgrade, database._alembic_config(), "0016")
        assert await _revision(database) == "0016"
        tables = await _tables(database)
        assert "library_archive_reviews" not in tables
        assert "library_archive_review_events" not in tables
        assert "retry_count" not in await _columns(database, "library_quarantine_intents")
        await database.migrate()
        assert await _revision(database) == "0019"
    finally:
        await database.close()


async def test_0018_creates_remote_probes_and_rolls_back(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path}/upgrade0018.db")
    try:
        await database.migrate()
        assert await _revision(database) == "0019"
        assert "library_remote_probes" in await _tables(database)
        await asyncio.to_thread(command.downgrade, database._alembic_config(), "0018")
        assert await _revision(database) == "0018"
        indexes = await _index_names(database, "library_remote_probes")
        assert "uq_library_remote_probe_active_account" in indexes
        await asyncio.to_thread(command.downgrade, database._alembic_config(), "0017")
        assert await _revision(database) == "0017"
        assert "library_remote_probes" not in await _tables(database)
        assert "library_archive_reviews" in await _tables(database)
        await database.migrate()
        assert await _revision(database) == "0019"
    finally:
        await database.close()


async def test_0019_queue_fields_backfill_and_rollback_guard(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path}/upgrade0019.db")
    try:
        await database.migrate()
        assert await _revision(database) == "0019"
        assert {"batch_id", "expires_at", "cancelled_by_name", "cancel_reason"} <= await _columns(
            database, "library_remote_probes"
        )
        assert "library_remote_probe_batches" in await _tables(database)
        indexes = await _index_names(database, "library_remote_probes")
        assert "uq_library_remote_probe_active_target" in indexes
        assert "uq_library_remote_probe_running_account" in indexes
        assert "uq_library_remote_probe_active_account" not in indexes

        await asyncio.to_thread(command.downgrade, database._alembic_config(), "0018")
        assert await _revision(database) == "0018"
        assert "uq_library_remote_probe_active_account" in await _index_names(
            database, "library_remote_probes"
        )
        assert "library_remote_probe_batches" not in await _tables(database)
        assert "expires_at" not in await _columns(database, "library_remote_probes")

        async with database.engine.begin() as conn:
            await conn.exec_driver_sql(
                "INSERT INTO accounts (phone, status, created_at, updated_at)"
                " VALUES ('+100019', 'offline', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
            await conn.exec_driver_sql(
                "INSERT INTO libraries (name, account_id, channel_id, created_at, updated_at)"
                " VALUES ('Legacy queue', 1, 777019, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
            await conn.exec_driver_sql(
                "INSERT INTO library_files (library_id, rel_path, name, created_at, updated_at)"
                " VALUES (1, 'legacy-queue.mkv', 'legacy-queue.mkv', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )
            await conn.exec_driver_sql(
                "INSERT INTO library_remote_probes"
                " (library_id, file_id, version_uuid, target_role, account_id, state, result_code,"
                "  detail, total_parts, checked_parts, layout_hash, target_fingerprint, attempt_count,"
                "  created_by_name, created_at, updated_at)"
                " VALUES (1, 1, 'v1', 'candidate', 1, 'queued', '', '', 1, 0, '', '', 0, '',"
                "  CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )

        await database.migrate()
        assert await _revision(database) == "0019"
        async with database.engine.connect() as conn:
            row = (
                await conn.exec_driver_sql(
                    "SELECT batch_id, expires_at, state FROM library_remote_probes WHERE version_uuid = 'v1'"
                )
            ).one()
        assert row[0] == ""
        assert row[1] is not None
        assert row[2] == "queued"

        async with database.engine.begin() as conn:
            await conn.exec_driver_sql(
                "INSERT INTO library_remote_probes"
                " (library_id, file_id, version_uuid, target_role, account_id, state, result_code,"
                "  detail, total_parts, checked_parts, layout_hash, target_fingerprint, attempt_count,"
                "  created_by_name, created_at, updated_at)"
                " VALUES (1, 1, 'v2', 'candidate', 1, 'queued', '', '', 1, 0, '', '', 0, '',"
                "  CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)"
            )

        failed = False
        try:
            await asyncio.to_thread(command.downgrade, database._alembic_config(), "0018")
        except Exception as exc:
            failed = True
            assert "multiple active remote probes exist for one account" in str(exc)
        assert failed
        assert await _revision(database) == "0019"

        async with database.engine.begin() as conn:
            await conn.exec_driver_sql(
                "UPDATE library_remote_probes SET state = 'cancelled', result_code = 'cancelled'"
                " WHERE version_uuid = 'v2'"
            )
        await asyncio.to_thread(command.downgrade, database._alembic_config(), "0018")
        assert await _revision(database) == "0018"
        async with database.engine.connect() as conn:
            count = (await conn.exec_driver_sql("SELECT count(*) FROM library_remote_probes")).scalar()
        assert count == 2
        assert "expires_at" not in await _columns(database, "library_remote_probes")
        await database.migrate()
        assert await _revision(database) == "0019"
        assert "library_remote_probe_batches" in await _tables(database)
    finally:
        await database.close()
