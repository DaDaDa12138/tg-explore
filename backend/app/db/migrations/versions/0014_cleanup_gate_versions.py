"""P0 cleanup gate, digest provenance, immutable versions and manifest ledger.

Revision ID: 0014
Revises: 0013
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("library_files") as batch:
        batch.add_column(sa.Column("hash_provenance", sa.String(32), nullable=False, server_default=sa.text("'legacy_unknown'")))
        batch.add_column(sa.Column("version_uuid", sa.String(64), nullable=False, server_default=sa.text("''")))
        batch.add_column(sa.Column("cleanup_state", sa.String(16), nullable=False, server_default=sa.text("'retained'")))
        batch.add_column(sa.Column("cleanup_reason", sa.String(255), nullable=False, server_default=sa.text("''")))
        batch.add_column(sa.Column("cleanup_receipt", sa.JSON(), nullable=True))
        batch.add_column(sa.Column("cleanup_checked_at", sa.DateTime(), nullable=True))

    with op.batch_alter_table("library_file_checks") as batch:
        batch.add_column(sa.Column("content_sha256", sa.String(64), nullable=False, server_default=sa.text("''")))
        batch.add_column(sa.Column("hash_provenance", sa.String(32), nullable=False, server_default=sa.text("'legacy_unknown'")))
        batch.add_column(sa.Column("layout_version", sa.Integer(), nullable=False, server_default=sa.text("0")))
        batch.add_column(sa.Column("version_uuid", sa.String(64), nullable=False, server_default=sa.text("''")))

    op.create_table(
        "library_source_cleanups",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("library_files.id", ondelete="CASCADE"), nullable=False),
        sa.Column("library_id", sa.Integer(), sa.ForeignKey("libraries.id", ondelete="CASCADE"), nullable=False),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("library_jobs.id", ondelete="SET NULL"), nullable=True),
        sa.Column("version_uuid", sa.String(64), nullable=False, server_default=sa.text("''")),
        sa.Column("layout_hash", sa.String(64), nullable=False, server_default=sa.text("''")),
        sa.Column("check_id", sa.Integer(), nullable=True),
        sa.Column("manifest_generation", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("manifest_sha256", sa.String(64), nullable=False, server_default=sa.text("''")),
        sa.Column("source_path", sa.String(2048), nullable=False, server_default=sa.text("''")),
        sa.Column("source_size", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("source_mtime_ns", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("source_ino", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("source_dev", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("state", sa.String(16), nullable=False, server_default=sa.text("'eligible'")),
        sa.Column("reason", sa.String(255), nullable=False, server_default=sa.text("''")),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_library_source_cleanups_file_id", "library_source_cleanups", ["file_id"])
    op.create_index("ix_library_source_cleanups_library_id", "library_source_cleanups", ["library_id"])
    op.create_index("ix_library_source_cleanups_job_id", "library_source_cleanups", ["job_id"])

    op.create_table(
        "library_manifest_generations",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("library_jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("uuid", sa.String(64), nullable=False, server_default=sa.text("''")),
        sa.Column("payload", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("sha256", sa.String(64), nullable=False, server_default=sa.text("''")),
        sa.Column("size", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("source_hash", sa.String(64), nullable=False, server_default=sa.text("''")),
        sa.Column("manifest_created_at", sa.DateTime(), nullable=True),
        sa.Column("state", sa.String(16), nullable=False, server_default=sa.text("'pending'")),
        sa.Column("random_id", sa.BigInteger(), nullable=True),
        sa.Column("message_id", sa.Integer(), nullable=True),
        sa.Column("document_id", sa.BigInteger(), nullable=True),
        sa.Column("error", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("job_id", "generation", name="uq_manifest_generation"),
    )
    op.create_index("ix_library_manifest_generations_job_id", "library_manifest_generations", ["job_id"])

    op.create_table(
        "library_file_versions",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("library_files.id", ondelete="CASCADE"), nullable=False),
        sa.Column("version_uuid", sa.String(64), nullable=False),
        sa.Column("size", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("mtime_ns", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("sha256", sa.String(64), nullable=False, server_default=sa.text("''")),
        sa.Column("hash_provenance", sa.String(32), nullable=False, server_default=sa.text("'legacy_unknown'")),
        sa.Column("parts_json", sa.JSON(), nullable=True),
        sa.Column("state", sa.String(16), nullable=False, server_default=sa.text("'staging'")),
        sa.Column("published_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("file_id", "version_uuid", name="uq_file_version"),
    )
    op.create_index("ix_library_file_versions_file_id", "library_file_versions", ["file_id"])


def downgrade() -> None:
    op.drop_index("ix_library_file_versions_file_id", table_name="library_file_versions")
    op.drop_table("library_file_versions")
    op.drop_index("ix_library_manifest_generations_job_id", table_name="library_manifest_generations")
    op.drop_table("library_manifest_generations")
    op.drop_index("ix_library_source_cleanups_job_id", table_name="library_source_cleanups")
    op.drop_index("ix_library_source_cleanups_library_id", table_name="library_source_cleanups")
    op.drop_index("ix_library_source_cleanups_file_id", table_name="library_source_cleanups")
    op.drop_table("library_source_cleanups")
    with op.batch_alter_table("library_file_checks") as batch:
        for name in ("version_uuid", "layout_version", "hash_provenance", "content_sha256"):
            batch.drop_column(name)
    with op.batch_alter_table("library_files") as batch:
        for name in ("cleanup_checked_at", "cleanup_receipt", "cleanup_reason", "cleanup_state", "version_uuid", "hash_provenance"):
            batch.drop_column(name)
