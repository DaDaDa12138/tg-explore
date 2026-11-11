"""One-time adoption of a database created before Alembic existed.

Revision 0001 is the schema every current install already has. A volume created by an
older release may still miss a column, an index or the relaxed rss_feeds.route_id, so
the first start after the upgrade runs these idempotent repairs once and then stamps
the database at 0001. Versioned databases never enter this module: from then on every
schema change is a revision with an upgrade and a downgrade.
"""
from __future__ import annotations

import logging

from sqlalchemy import inspect

from app.db.models import Base

log = logging.getLogger(__name__)


def _add_missing_columns(sync_conn) -> None:
    """Add the columns a pre-Alembic /data volume is missing.

    This runs once, when the database is adopted at revision 0001; later schema
    changes are revisions, so this helper never has to grow again.
    """
    inspector = inspect(sync_conn)
    for table in Base.metadata.sorted_tables:
        try:
            existing = {column["name"] for column in inspector.get_columns(table.name)}
        except Exception:  # table does not exist yet
            continue
        for column in table.columns:
            if column.name in existing:
                continue
            default = getattr(column.server_default, "arg", None)
            literal = getattr(default, "text", None) or (str(default) if default is not None else None)
            if not column.nullable and literal is None:
                log.warning("skipping NOT NULL column %s.%s without default", table.name, column.name)
                continue
            ddl = (
                f'ALTER TABLE "{table.name}" ADD COLUMN "{column.name}" '
                f"{column.type.compile(dialect=sync_conn.dialect)}"
            )
            if literal is not None:
                ddl += f" DEFAULT {literal}"
            sync_conn.exec_driver_sql(ddl)
            log.info("schema upgrade: added column %s.%s", table.name, column.name)


def _add_missing_indexes(sync_conn) -> None:
    """Create the indexes a release added to a table that already exists.

    `create_all` builds an index together with its table, so a fresh database gets
    them and an existing /data volume keeps the old shape -- and keeps scanning the
    deliveries table for every stats poll and metrics scrape. Creating them by name
    is idempotent and cheap (the table is small; the scan it removes is not).
    """
    inspector = inspect(sync_conn)
    for table in Base.metadata.sorted_tables:
        try:
            existing = {index["name"] for index in inspector.get_indexes(table.name)}
        except Exception:  # table does not exist yet
            continue
        for index in table.indexes:
            if index.name in existing:
                continue
            try:
                index.create(sync_conn)
                log.info("schema upgrade: created index %s", index.name)
            except Exception as exc:  # an index is an optimisation, not a schema
                log.warning("could not create index %s: %s", index.name, exc)


def _relax_rss_feed_route(sync_conn) -> None:
    """Rebuild `rss_feeds` so a feed no longer has to belong to a rule.

    SQLite cannot drop a NOT NULL constraint in place, and the table is small, so the
    twelve-step dance is worth it: create the same table without the constraint, copy
    every row, drop, rename, recreate the indexes. Foreign keys have to be off while
    the parent table is dropped, or the drop would cascade into every stored item.
    """
    info = sync_conn.exec_driver_sql('PRAGMA table_info("rss_feeds")').fetchall()
    if not info:
        return
    route = next((row for row in info if row[1] == "route_id"), None)
    if route is None or not route[3]:
        return
    columns = [row[1] for row in info]
    foreign = {
        "account_id": " REFERENCES accounts(id) ON DELETE CASCADE",
        "route_id": " REFERENCES routes(id) ON DELETE CASCADE",
    }
    parts = []
    for _cid, name, type_, notnull, default, pk in info:
        piece = f'"{name}" {type_}'
        if pk:
            piece += " PRIMARY KEY"
        if notnull and name != "route_id":
            piece += " NOT NULL"
        if default is not None:
            piece += f" DEFAULT {default}"
        if name in foreign:
            piece += foreign[name]
        parts.append(piece)
    indexes = [
        row[0]
        for row in sync_conn.exec_driver_sql(
            "SELECT sql FROM sqlite_master WHERE type='index' AND tbl_name='rss_feeds' AND sql IS NOT NULL"
        ).fetchall()
    ]
    log.info("schema upgrade: rebuilding rss_feeds so a feed does not need a rule")
    names = ", ".join(f'"{name}"' for name in columns)
    sync_conn.exec_driver_sql("PRAGMA foreign_keys=OFF")
    try:
        sync_conn.exec_driver_sql(f'CREATE TABLE "rss_feeds_new" ({", ".join(parts)})')
        sync_conn.exec_driver_sql(f'INSERT INTO "rss_feeds_new" ({names}) SELECT {names} FROM "rss_feeds"')
        sync_conn.exec_driver_sql('DROP TABLE "rss_feeds"')
        sync_conn.exec_driver_sql('ALTER TABLE "rss_feeds_new" RENAME TO "rss_feeds"')
        for sql in indexes:
            sync_conn.exec_driver_sql(sql)
    finally:
        sync_conn.exec_driver_sql("PRAGMA foreign_keys=ON")


def _backfill_rss_feed_sources(sync_conn) -> None:
    """Give every rule-bound feed the channels that rule reads.

    A feed used to *be* the RSS view of a rule, so its channels were implicit. They are
    explicit now; without this step an upgraded install would keep serving a feed that
    silently stopped growing.
    """
    rows = sync_conn.exec_driver_sql("SELECT id, route_id FROM rss_feeds WHERE route_id IS NOT NULL").fetchall()
    for feed_id, route_id in rows:
        already = sync_conn.exec_driver_sql(
            "SELECT 1 FROM rss_feed_sources WHERE feed_id = ? LIMIT 1", (feed_id,)
        ).fetchone()
        if already:
            continue
        route = sync_conn.exec_driver_sql("SELECT source_id, folder_id FROM routes WHERE id = ?", (route_id,)).fetchone()
        if route is None:
            continue
        source_id, folder_id = route
        if source_id:
            members = [(source_id,)]
        elif folder_id:
            members = sync_conn.exec_driver_sql(
                "SELECT source_id FROM folder_sources WHERE folder_id = ?", (folder_id,)
            ).fetchall()
        else:
            members = []
        for (member,) in members:
            sync_conn.exec_driver_sql(
                "INSERT OR IGNORE INTO rss_feed_sources (feed_id, source_id, created_at, updated_at) "
                "VALUES (?, ?, CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
                (feed_id, member),
            )
        if members:
            log.info("schema upgrade: feed %s now lists %s channel(s) of route %s", feed_id, len(members), route_id)


def adopt_legacy_schema(sync_conn) -> None:
    """Make a pre-Alembic database match revision 0001, without dropping data."""
    # A volume left behind by an interrupted upgrade can miss whole tables; the helpers
    # below only touch tables that exist, so create the rest first.
    Base.metadata.create_all(sync_conn)
    _relax_rss_feed_route(sync_conn)
    _add_missing_columns(sync_conn)
    _add_missing_indexes(sync_conn)
    _backfill_rss_feed_sources(sync_conn)
