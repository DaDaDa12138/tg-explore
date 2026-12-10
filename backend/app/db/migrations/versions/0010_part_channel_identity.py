"""Give every Telegram part an explicit peer identity (AUD-022).

Revision ID: 0010
Revises: 0009
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "library_parts",
        sa.Column("channel_id", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
    )
    # Existing rows were uploaded by their library's current channel. Backfill
    # is deliberately explicit: rows whose library is gone stay at 0 and are
    # treated as unknown by cleanup instead of guessing a peer.
    op.execute(
        """
        UPDATE library_parts
        SET channel_id = (
            SELECT libraries.channel_id
            FROM library_files
            JOIN libraries ON libraries.id = library_files.library_id
            WHERE library_files.id = library_parts.file_id
        )
        WHERE channel_id = 0
        """
    )


def downgrade() -> None:
    with op.batch_alter_table("library_parts") as batch:
        batch.drop_column("channel_id")
