"""Alembic environment: the single source of schema truth.

The application runs these migrations at startup (see `Database.migrate`), so this
module must work with a programmatically built `Config` that has no ini file.  The
CLI path (`alembic -c backend/alembic.ini ...`) reads the same URL from DATABASE_URL
or falls back to the default data directory.
"""
from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

from app.db.models import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata


def _database_url() -> str:
    configured = config.get_main_option("sqlalchemy.url")
    if configured:
        return configured
    if url := os.environ.get("DATABASE_URL"):
        return url
    # The CLI runs with DATA_DIR=/data in the container; a hardcoded "data" would create
    # an empty /app/data/tgcopy.db that the application never opens.
    return f"sqlite:///{os.environ.get('DATA_DIR', 'data')}/tgcopy.db"


def run_migrations_offline() -> None:
    context.configure(
        url=_database_url(),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
        render_as_batch=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = _database_url()
    connectable = engine_from_config(section, prefix="sqlalchemy.", poolclass=pool.NullPool)
    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            compare_type=True,
            # SQLite cannot ALTER most things in place; batch mode rebuilds the table
            # for future revisions instead of emitting unsupported DDL.
            render_as_batch=True,
        )
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
