"""Persist independent per-file verification evidence.

Revision ID: 0012
Revises: 0011
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "library_file_checks",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("file_id", sa.Integer(), nullable=False),
        sa.Column("library_id", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=True),
        sa.Column("account_id", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("channel_id", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("file_version", sa.String(64), nullable=False, server_default=sa.text("''")),
        sa.Column("layout_hash", sa.String(64), nullable=False, server_default=sa.text("''")),
        sa.Column("mode", sa.String(16), nullable=False, server_default=sa.text("'size'")),
        sa.Column("result", sa.String(16), nullable=False, server_default=sa.text("'queued'")),
        sa.Column("error_category", sa.String(32), nullable=False, server_default=sa.text("''")),
        sa.Column("error_message", sa.String(255), nullable=False, server_default=sa.text("''")),
        sa.Column("bytes_checked", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["file_id"], ["library_files.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["library_id"], ["libraries.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["job_id"], ["library_jobs.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_library_file_checks_file_id", "library_file_checks", ["file_id"])
    op.create_index("ix_library_file_checks_library_id", "library_file_checks", ["library_id"])
    op.create_index("ix_library_file_checks_job_id", "library_file_checks", ["job_id"])
    op.create_index(
        "ix_library_file_checks_file_id_id", "library_file_checks", ["file_id", "id"]
    )
    op.create_index(
        "ix_library_file_checks_evidence",
        "library_file_checks",
        ["file_id", "file_version", "layout_hash", "mode", "result"],
    )
    op.create_index(
        "uq_library_file_checks_active",
        "library_file_checks",
        ["file_id"],
        unique=True,
        sqlite_where=sa.text("result IN ('queued', 'running')"),
    )


def downgrade() -> None:
    op.drop_table("library_file_checks")
