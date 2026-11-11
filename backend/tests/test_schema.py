"""Schema upgrades must not leave a pooled connection with foreign keys disabled.

SQLite only honours "PRAGMA foreign_keys" while no transaction is open, and the driver
starts one lazily at the first INSERT. The table rebuild therefore turns the pragma off
successfully but cannot turn it back on, so the connection would return to the pool with
cascade deletes silently disabled.
"""
from __future__ import annotations

from app.db.models import Account, Base, RssFeed, RssItem
from app.db.session import Database
from app.utils import now
from sqlalchemy import func, select


async def _create_legacy_schema(database: Database) -> None:
    """Build the tables the way an /data volume from before Alembic looks."""
    async with database.engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)


async def _legacy_feeds(database: Database) -> None:
    """Put rss_feeds back to the shape where a feed had to belong to a rule."""
    async with database.engine.begin() as conn:
        await conn.exec_driver_sql(
            'CREATE TABLE "rss_feeds_legacy" ('
            "id INTEGER NOT NULL PRIMARY KEY, route_id INTEGER NOT NULL,"
            " account_id INTEGER NOT NULL REFERENCES accounts(id) ON DELETE CASCADE,"
            " token VARCHAR(48) NOT NULL, enabled BOOLEAN NOT NULL, title VARCHAR(255),"
            " description VARCHAR(1024), language VARCHAR(16) NOT NULL, max_items INTEGER NOT NULL,"
            " include_media BOOLEAN NOT NULL, media_max_bytes BIGINT NOT NULL, last_fetched_at DATETIME,"
            " fetch_count INTEGER NOT NULL, seeded_at DATETIME, block_ads BOOLEAN NOT NULL,"
            " created_at DATETIME NOT NULL, updated_at DATETIME NOT NULL)"
        )
        await conn.exec_driver_sql('DROP TABLE "rss_feeds"')
        await conn.exec_driver_sql('ALTER TABLE "rss_feeds_legacy" RENAME TO "rss_feeds"')


async def test_an_index_added_later_is_created_on_an_existing_database(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path}/index.db")
    try:
        await _create_legacy_schema(database)
        # An /data volume created by an older release has the table but not the index.
        async with database.engine.begin() as conn:
            for name in ("ix_deliveries_sent", "ix_deliveries_updated", "ix_deliveries_sent_at"):
                await conn.exec_driver_sql(f"DROP INDEX {name}")
        await database.migrate()
        async with database.engine.connect() as conn:
            names = {row[1] for row in (await conn.exec_driver_sql("PRAGMA index_list(deliveries)")).all()}
    finally:
        await database.close()
    assert {"ix_deliveries_sent", "ix_deliveries_updated", "ix_deliveries_sent_at"} <= names


async def test_the_schema_rebuild_leaves_foreign_keys_on(tmp_path):
    database = Database(f"sqlite+aiosqlite:///{tmp_path}/legacy.db")
    try:
        await _create_legacy_schema(database)
        await _legacy_feeds(database)
        # This run takes the rebuild path: it has to switch foreign keys off, and the
        # "on" that follows runs inside the transaction, where it does nothing.
        await database.migrate()

        async with database.engine.connect() as conn:
            assert (await conn.exec_driver_sql("PRAGMA foreign_keys")).scalar() == 1

        async with database.write() as session:
            session.add(Account(id=1, phone="+100"))
            await session.flush()
            feed = RssFeed(route_id=None, account_id=1, token="t" * 32, title="x")
            session.add(feed)
            await session.flush()
            session.add(
                RssItem(
                    feed_id=feed.id,
                    src_channel_id=555,
                    src_msg_id=1,
                    channel_title="源频道",
                    title="t",
                    text="t",
                    html="<p>t</p>",
                    link="https://t.me/news/1",
                    published_at=now(),
                )
            )
        async with database.write() as session:
            await session.delete(await session.get(RssFeed, 1))
        async with database.read() as session:
            # Without the pragma the item would survive its feed and be inherited by the
            # next subscription, because SQLite reuses the highest id.
            assert (await session.scalar(select(func.count()).select_from(RssItem))) == 0
    finally:
        await database.close()
