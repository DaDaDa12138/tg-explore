"""Persist cleanup quarantine intents before the source rename.

Revision ID: 0016
Revises: 0015
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "library_quarantine_intents",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("attempt_id", sa.String(64), nullable=False),
        sa.Column("library_id", sa.Integer(), sa.ForeignKey("libraries.id", ondelete="SET NULL"), nullable=True),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("library_files.id", ondelete="SET NULL"), nullable=True),
        sa.Column("version_uuid", sa.String(64), nullable=False, server_default=sa.text("''")),
        sa.Column("job_id", sa.Integer(), nullable=True),
        sa.Column("check_id", sa.Integer(), nullable=True),
        sa.Column("manifest_generation", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("source_path", sa.String(2048), nullable=False, server_default=sa.text("''")),
        sa.Column("quarantine_path", sa.String(2048), nullable=False, server_default=sa.text("''")),
        sa.Column("source_size", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("source_mtime_ns", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("source_ino", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("source_dev", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("source_ctime_ns", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("state", sa.String(24), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("outcome", sa.String(32), nullable=False, server_default=sa.text("''")),
        sa.Column("detail", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("attempt_id", name="uq_quarantine_attempt"),
    )
    op.create_index("ix_library_quarantine_intents_library_id", "library_quarantine_intents", ["library_id"])
    op.create_index("ix_library_quarantine_intents_file_id", "library_quarantine_intents", ["file_id"])
    op.create_index("ix_library_quarantine_intents_job_id", "library_quarantine_intents", ["job_id"])


def downgrade() -> None:
    op.drop_index("ix_library_quarantine_intents_job_id", table_name="library_quarantine_intents")
    op.drop_index("ix_library_quarantine_intents_file_id", table_name="library_quarantine_intents")
    op.drop_index("ix_library_quarantine_intents_library_id", table_name="library_quarantine_intents")
    op.drop_table("library_quarantine_intents")
