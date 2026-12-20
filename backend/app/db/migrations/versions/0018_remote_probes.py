"""Persist exact-version metadata-only Telegram probes.

Revision ID: 0018
Revises: 0017
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "library_remote_probes",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("library_id", sa.Integer(), sa.ForeignKey("libraries.id", ondelete="CASCADE"), nullable=False),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("library_files.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version_uuid", sa.String(64), nullable=False),
        sa.Column("target_role", sa.String(16), nullable=False, server_default=sa.text("'current'")),
        sa.Column("account_id", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default=sa.text("'queued'")),
        sa.Column("result_code", sa.String(32), nullable=False, server_default=sa.text("''")),
        sa.Column("detail", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("total_parts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("checked_parts", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("failed_part", sa.Integer(), nullable=True),
        sa.Column("retry_after_seconds", sa.Integer(), nullable=True),
        sa.Column("layout_hash", sa.String(64), nullable=False, server_default=sa.text("''")),
        sa.Column("target_fingerprint", sa.String(64), nullable=False, server_default=sa.text("''")),
        sa.Column("attempt_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_by_name", sa.String(128), nullable=False, server_default=sa.text("''")),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_library_remote_probes_library_id", "library_remote_probes", ["library_id"])
    op.create_index("ix_library_remote_probes_file_id", "library_remote_probes", ["file_id"])
    op.create_index("ix_library_remote_probes_account_id", "library_remote_probes", ["account_id"])
    op.create_index(
        "uq_library_remote_probe_active_account",
        "library_remote_probes",
        ["account_id"],
        unique=True,
        sqlite_where=sa.text("state IN ('queued','running')"),
    )
    op.create_index(
        "ix_library_remote_probes_exact_target",
        "library_remote_probes",
        ["library_id", "file_id", "version_uuid", "id"],
    )


def downgrade() -> None:
    op.drop_index("ix_library_remote_probes_exact_target", table_name="library_remote_probes")
    op.drop_index("uq_library_remote_probe_active_account", table_name="library_remote_probes")
    op.drop_index("ix_library_remote_probes_account_id", table_name="library_remote_probes")
    op.drop_index("ix_library_remote_probes_file_id", table_name="library_remote_probes")
    op.drop_index("ix_library_remote_probes_library_id", table_name="library_remote_probes")
    op.drop_table("library_remote_probes")
