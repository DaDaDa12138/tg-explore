"""Queue metadata for exact-version remote probes.

Revision ID: 0019
Revises: 0018
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("library_remote_probes") as batch:
        batch.add_column(sa.Column("batch_id", sa.String(80), nullable=False, server_default=sa.text("''")))
        batch.add_column(sa.Column("expires_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("cancelled_by_name", sa.String(128), nullable=False, server_default=sa.text("''")))
        batch.add_column(sa.Column("cancel_reason", sa.String(256), nullable=False, server_default=sa.text("''")))
    op.drop_index("uq_library_remote_probe_active_account", table_name="library_remote_probes")
    op.create_index("ix_library_remote_probes_account_state", "library_remote_probes", ["account_id", "state"])
    op.create_index(
        "uq_library_remote_probe_running_account",
        "library_remote_probes",
        ["account_id"],
        unique=True,
        sqlite_where=sa.text("state = 'running'"),
    )
    op.create_index("ix_library_remote_probes_library_state", "library_remote_probes", ["library_id", "state", "id"])
    op.create_index("ix_library_remote_probes_batch", "library_remote_probes", ["batch_id", "id"])
    op.create_index(
        "uq_library_remote_probe_active_target",
        "library_remote_probes",
        ["library_id", "file_id", "version_uuid", "target_role"],
        unique=True,
        sqlite_where=sa.text("state IN ('queued','running')"),
    )
    op.create_table(
        "library_remote_probe_batches",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("library_id", sa.Integer(), sa.ForeignKey("libraries.id", ondelete="CASCADE"), nullable=False),
        sa.Column("request_key", sa.String(80), nullable=False),
        sa.Column("target_keys_json", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("probe_ids_json", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("created_by", sa.Integer(), nullable=True),
        sa.Column("created_by_name", sa.String(128), nullable=False, server_default=sa.text("''")),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_library_remote_probe_batches_library_id", "library_remote_probe_batches", ["library_id"])
    op.create_index(
        "uq_library_remote_probe_batch_key",
        "library_remote_probe_batches",
        ["library_id", "request_key"],
        unique=True,
    )
    # Existing active rows predate per-batch TTL.  Give queued rows a bounded
    # lifetime; a running row already has its attempt started and is left alone.
    op.execute(
        sa.text(
            "UPDATE library_remote_probes "
            "SET expires_at = datetime(created_at, '+30 minutes') "
            "WHERE state = 'queued' AND expires_at IS NULL"
        )
    )


def downgrade() -> None:
    conn = op.get_bind()
    duplicate = conn.execute(
        sa.text(
            "SELECT account_id FROM library_remote_probes "
            "WHERE state IN ('queued', 'running') "
            "GROUP BY account_id HAVING COUNT(*) > 1 LIMIT 1"
        )
    ).first()
    if duplicate is not None:
        raise RuntimeError(
            "refusing to downgrade 0019: multiple active remote probes exist for one "
            "account and would violate the 0018 unique index; cancel or expire them first"
        )
    op.drop_index("uq_library_remote_probe_active_target", table_name="library_remote_probes")
    op.drop_index("ix_library_remote_probes_batch", table_name="library_remote_probes")
    op.drop_index("uq_library_remote_probe_batch_key", table_name="library_remote_probe_batches")
    op.drop_index("ix_library_remote_probe_batches_library_id", table_name="library_remote_probe_batches")
    op.drop_table("library_remote_probe_batches")
    op.drop_index("ix_library_remote_probes_library_state", table_name="library_remote_probes")
    op.drop_index("uq_library_remote_probe_running_account", table_name="library_remote_probes")
    op.drop_index("ix_library_remote_probes_account_state", table_name="library_remote_probes")
    op.create_index(
        "uq_library_remote_probe_active_account",
        "library_remote_probes",
        ["account_id"],
        unique=True,
        sqlite_where=sa.text("state IN ('queued','running')"),
    )
    with op.batch_alter_table("library_remote_probes") as batch:
        batch.drop_column("cancel_reason")
        batch.drop_column("cancelled_by_name")
        batch.drop_column("expires_at")
        batch.drop_column("batch_id")
