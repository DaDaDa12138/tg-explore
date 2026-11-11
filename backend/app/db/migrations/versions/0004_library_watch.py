"""media library: per-library auto-upload inbox

Revision ID: 0004
Revises: 0003
Create Date: 2026-11-06 16:40:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0004"
down_revision: str | None = "0003"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

LIBRARY_COLUMNS = (
    sa.Column("id", sa.Integer(), nullable=False),
    sa.Column("name", sa.String(length=128), nullable=False),
    sa.Column("account_id", sa.Integer(), nullable=False),
    sa.Column("destination_id", sa.Integer(), nullable=True),
    sa.Column("channel_id", sa.BigInteger(), nullable=False),
    sa.Column("channel_access_hash", sa.BigInteger(), nullable=True),
    sa.Column("channel_title", sa.String(length=255), server_default=sa.text("''"), nullable=False),
    sa.Column("part_bytes", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
    sa.Column("verify_mode", sa.String(length=16), server_default=sa.text("'sample'"), nullable=False),
    sa.Column("enabled", sa.Boolean(), server_default=sa.text("1"), nullable=False),
    sa.Column("dav_token_hash", sa.String(length=64), server_default=sa.text("''"), nullable=False),
    sa.Column("dav_token_hint", sa.String(length=16), server_default=sa.text("''"), nullable=False),
    sa.Column("dav_enabled", sa.Boolean(), server_default=sa.text("1"), nullable=False),
    sa.Column("last_upload_at", sa.DateTime(), nullable=True),
    sa.Column("root", sa.String(length=1024), server_default=sa.text("''"), nullable=False),
    sa.Column("writable", sa.Boolean(), server_default=sa.text("0"), nullable=False),
    sa.Column("watch_dir", sa.String(length=1024), server_default=sa.text("''"), nullable=False),
    sa.Column("watch_enabled", sa.Boolean(), server_default=sa.text("0"), nullable=False),
    sa.Column("created_at", sa.DateTime(), nullable=False),
    sa.Column("updated_at", sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="CASCADE"),
    sa.ForeignKeyConstraint(["destination_id"], ["destinations.id"], ondelete="SET NULL"),
    sa.PrimaryKeyConstraint("id"),
    sa.UniqueConstraint("name"),
)


def upgrade() -> None:
    # SQLite appends ADD COLUMN columns after the timestamp mixin columns; the
    # ORM declares watch_* before created_at/updated_at, so rebuild the table.
    op.create_table("libraries_new", *LIBRARY_COLUMNS)
    op.execute(
        """
        INSERT INTO libraries_new (
            id, name, account_id, destination_id, channel_id,
            channel_access_hash, channel_title, part_bytes, verify_mode,
            enabled, dav_token_hash, dav_token_hint, dav_enabled,
            last_upload_at, root, writable, watch_dir, watch_enabled,
            created_at, updated_at
        )
        SELECT
            id, name, account_id, destination_id, channel_id,
            channel_access_hash, channel_title, part_bytes, verify_mode,
            enabled, dav_token_hash, dav_token_hint, dav_enabled,
            last_upload_at, root, writable, '', 0, created_at, updated_at
        FROM libraries
        """
    )
    op.drop_table("libraries")
    op.rename_table("libraries_new", "libraries")
    op.create_index("ix_libraries_account_id", "libraries", ["account_id"], unique=False)
    op.create_index("ix_libraries_destination_id", "libraries", ["destination_id"], unique=False)


def downgrade() -> None:
    old_columns = tuple(col for col in LIBRARY_COLUMNS if col.name not in {"watch_dir", "watch_enabled"})
    op.create_table("libraries_old", *old_columns)
    op.execute(
        """
        INSERT INTO libraries_old (
            id, name, account_id, destination_id, channel_id,
            channel_access_hash, channel_title, part_bytes, verify_mode,
            enabled, dav_token_hash, dav_token_hint, dav_enabled,
            last_upload_at, root, writable, created_at, updated_at
        )
        SELECT
            id, name, account_id, destination_id, channel_id,
            channel_access_hash, channel_title, part_bytes, verify_mode,
            enabled, dav_token_hash, dav_token_hint, dav_enabled,
            last_upload_at, root, writable, created_at, updated_at
        FROM libraries
        """
    )
    op.drop_table("libraries")
    op.rename_table("libraries_old", "libraries")
    op.create_index("ix_libraries_account_id", "libraries", ["account_id"], unique=False)
    op.create_index("ix_libraries_destination_id", "libraries", ["destination_id"], unique=False)
