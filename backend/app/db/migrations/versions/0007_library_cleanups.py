"""durable library message-deletion intents

Revision ID: 0007
Revises: 0006
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "library_cleanups",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("library_id", sa.Integer(), sa.ForeignKey("libraries.id", ondelete="CASCADE"), nullable=False),
        sa.Column("file_id", sa.Integer(), nullable=True),
        sa.Column("account_id", sa.Integer(), nullable=True),
        sa.Column("channel_id", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("channel_access_hash", sa.BigInteger(), nullable=True),
        sa.Column("message_ids", sa.JSON(), nullable=True),
        sa.Column("state", sa.String(16), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("attempts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("last_error", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_library_cleanups_library_id", "library_cleanups", ["library_id"])
    op.create_index("ix_library_cleanups_file_id", "library_cleanups", ["file_id"])
    op.create_index("ix_library_cleanups_account_id", "library_cleanups", ["account_id"])


def downgrade() -> None:
    op.drop_index("ix_library_cleanups_account_id", table_name="library_cleanups")
    op.drop_index("ix_library_cleanups_file_id", table_name="library_cleanups")
    op.drop_index("ix_library_cleanups_library_id", table_name="library_cleanups")
    op.drop_table("library_cleanups")
