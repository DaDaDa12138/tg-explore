"""Persist part send intent, verification mode and superseded part evidence.

Revision ID: 0011
Revises: 0010
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "library_parts",
        sa.Column("send_random_id", sa.BigInteger(), nullable=True),
    )
    op.add_column(
        "library_parts",
        sa.Column("send_state", sa.String(16), nullable=False, server_default=sa.text("''")),
    )
    op.add_column(
        "library_parts",
        sa.Column("send_fingerprint", sa.String(64), nullable=False, server_default=sa.text("''")),
    )
    op.add_column(
        "library_files",
        sa.Column("verify_mode", sa.String(16), nullable=False, server_default=sa.text("''")),
    )
    op.add_column(
        "library_files",
        sa.Column("superseded_parts_json", sa.JSON(), nullable=True),
    )
    op.add_column(
        "library_files",
        sa.Column("superseded_at", sa.DateTime(), nullable=True),
    )


def downgrade() -> None:
    with op.batch_alter_table("library_files") as batch:
        batch.drop_column("superseded_at")
        batch.drop_column("superseded_parts_json")
        batch.drop_column("verify_mode")
    with op.batch_alter_table("library_parts") as batch:
        batch.drop_column("send_fingerprint")
        batch.drop_column("send_state")
        batch.drop_column("send_random_id")
