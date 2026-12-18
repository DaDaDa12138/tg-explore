"""Immutable remote identities, source snapshots and manifest intents.

Revision ID: 0013
Revises: 0012
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("library_parts") as batch:
        batch.add_column(sa.Column("remote_account_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("document_id", sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column("document_dc_id", sa.Integer(), nullable=True))
        batch.add_column(sa.Column("document_size", sa.BigInteger(), nullable=True))

    with op.batch_alter_table("library_files") as batch:
        batch.add_column(sa.Column("source_ino", sa.BigInteger(), nullable=False, server_default=sa.text("0")))
        batch.add_column(sa.Column("source_dev", sa.BigInteger(), nullable=False, server_default=sa.text("0")))

    with op.batch_alter_table("library_file_checks") as batch:
        batch.add_column(sa.Column("identity_state", sa.String(24), nullable=False, server_default=sa.text("''")))
        batch.add_column(sa.Column("observed_document_ids", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("hash_source", sa.String(32), nullable=False, server_default=sa.text("''")))
        batch.add_column(sa.Column("source_size", sa.BigInteger(), nullable=False, server_default=sa.text("0")))
        batch.add_column(sa.Column("source_mtime_ns", sa.BigInteger(), nullable=False, server_default=sa.text("0")))
        batch.add_column(sa.Column("source_ino", sa.BigInteger(), nullable=False, server_default=sa.text("0")))
        batch.add_column(sa.Column("source_dev", sa.BigInteger(), nullable=False, server_default=sa.text("0")))

    with op.batch_alter_table("library_jobs") as batch:
        batch.add_column(sa.Column("manifest_payload", sa.Text(), nullable=False, server_default=sa.text("''")))
        batch.add_column(sa.Column("manifest_sha256", sa.String(64), nullable=False, server_default=sa.text("''")))
        batch.add_column(sa.Column("manifest_size", sa.BigInteger(), nullable=False, server_default=sa.text("0")))
        batch.add_column(sa.Column("manifest_created_at", sa.DateTime(), nullable=True))
        batch.add_column(sa.Column("manifest_random_id", sa.BigInteger(), nullable=True))
        batch.add_column(sa.Column("manifest_generation", sa.Integer(), nullable=False, server_default=sa.text("0")))
        batch.add_column(sa.Column("manifest_source_hash", sa.String(64), nullable=False, server_default=sa.text("''")))
        batch.add_column(sa.Column("manifest_uuid", sa.String(64), nullable=False, server_default=sa.text("''")))
        batch.add_column(sa.Column("manifest_caption", sa.String(512), nullable=False, server_default=sa.text("''")))


def downgrade() -> None:
    with op.batch_alter_table("library_jobs") as batch:
        for name in (
            "manifest_caption", "manifest_uuid", "manifest_source_hash",
            "manifest_generation", "manifest_random_id", "manifest_created_at",
            "manifest_size", "manifest_sha256", "manifest_payload",
        ):
            batch.drop_column(name)
    with op.batch_alter_table("library_file_checks") as batch:
        for name in (
            "source_dev", "source_ino", "source_mtime_ns", "source_size",
            "hash_source", "observed_document_ids", "identity_state",
        ):
            batch.drop_column(name)
    with op.batch_alter_table("library_files") as batch:
        batch.drop_column("source_dev")
        batch.drop_column("source_ino")
    with op.batch_alter_table("library_parts") as batch:
        for name in ("document_size", "document_dc_id", "document_id", "remote_account_id"):
            batch.drop_column(name)
