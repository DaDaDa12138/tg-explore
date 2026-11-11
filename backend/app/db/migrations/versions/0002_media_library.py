"""media library: local folder trees stored as Telegram byte parts

Revision ID: 0002
Revises: 0001
Create Date: 2026-11-06 10:00:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0002"
down_revision: str | None = "0001"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "libraries",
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
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["account_id"], ["accounts.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["destination_id"], ["destinations.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("name"),
    )
    op.create_index("ix_libraries_account_id", "libraries", ["account_id"], unique=False)
    op.create_index("ix_libraries_destination_id", "libraries", ["destination_id"], unique=False)

    op.create_table(
        "library_jobs",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("library_id", sa.Integer(), nullable=False),
        sa.Column("kind", sa.String(length=16), server_default=sa.text("'upload'"), nullable=False),
        sa.Column("root", sa.String(length=1024), server_default=sa.text("''"), nullable=False),
        sa.Column("paths_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("options_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("status", sa.String(length=16), server_default=sa.text("'queued'"), nullable=False),
        sa.Column("total", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("done", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("skipped", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("failed", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("bytes_total", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("bytes_done", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("error", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("started_at", sa.DateTime(), nullable=True),
        sa.Column("finished_at", sa.DateTime(), nullable=True),
        sa.Column("next_run_at", sa.DateTime(), nullable=True),
        sa.Column("manifest_message_id", sa.Integer(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["library_id"], ["libraries.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_library_jobs_library_id", "library_jobs", ["library_id"], unique=False)

    op.create_table(
        "library_files",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("library_id", sa.Integer(), nullable=False),
        sa.Column("job_id", sa.Integer(), nullable=True),
        sa.Column("rel_path", sa.String(length=1024), nullable=False),
        sa.Column("name", sa.String(length=255), nullable=False),
        sa.Column("ext", sa.String(length=16), server_default=sa.text("''"), nullable=False),
        sa.Column("media_kind", sa.String(length=16), server_default=sa.text("'other'"), nullable=False),
        sa.Column("size", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("mtime_ns", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("sha256", sa.String(length=64), server_default=sa.text("''"), nullable=False),
        sa.Column("status", sa.String(length=16), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("error", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("next_attempt_at", sa.DateTime(), nullable=True),
        sa.Column("part_count", sa.Integer(), server_default=sa.text("0"), nullable=False),
        sa.Column("message_ids", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("parts_json", sa.JSON(none_as_null=True), nullable=True),
        sa.Column("tg_file_id", sa.BigInteger(), nullable=True),
        sa.Column("tg_access_hash", sa.BigInteger(), nullable=True),
        sa.Column("tg_dc_id", sa.Integer(), nullable=True),
        sa.Column("mime", sa.String(length=128), server_default=sa.text("''"), nullable=False),
        sa.Column("verified_at", sa.DateTime(), nullable=True),
        sa.Column("uploaded_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["job_id"], ["library_jobs.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["library_id"], ["libraries.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("library_id", "rel_path", name="uq_library_files_path"),
    )
    op.create_index("ix_library_files_library_id", "library_files", ["library_id"], unique=False)
    op.create_index("ix_library_files_job_id", "library_files", ["job_id"], unique=False)
    op.create_index("ix_library_files_status", "library_files", ["library_id", "status"], unique=False)
    op.create_index("ix_library_files_sha", "library_files", ["library_id", "sha256"], unique=False)

    op.create_table(
        "library_parts",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("file_id", sa.Integer(), nullable=False),
        sa.Column("idx", sa.Integer(), nullable=False),
        sa.Column("offset", sa.BigInteger(), nullable=False),
        sa.Column("length", sa.BigInteger(), nullable=False),
        sa.Column("message_id", sa.Integer(), nullable=True),
        sa.Column("status", sa.String(length=16), server_default=sa.text("'pending'"), nullable=False),
        sa.Column("sha256_local", sa.String(length=64), server_default=sa.text("''"), nullable=False),
        sa.Column("sha256_remote", sa.String(length=64), server_default=sa.text("''"), nullable=False),
        sa.Column("error", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["file_id"], ["library_files.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("file_id", "idx", name="uq_library_parts_idx"),
    )
    op.create_index("ix_library_parts_file_id", "library_parts", ["file_id"], unique=False)

    op.create_table(
        "library_traffic",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("library_id", sa.Integer(), nullable=False),
        sa.Column("bucket", sa.String(length=16), nullable=False),
        sa.Column("down_bytes", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("up_bytes", sa.BigInteger(), server_default=sa.text("0"), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("library_id", "bucket", name="uq_library_traffic_bucket"),
    )
    op.create_index("ix_library_traffic_library_id", "library_traffic", ["library_id"], unique=False)


def downgrade() -> None:
    op.drop_index("ix_library_traffic_library_id", table_name="library_traffic")
    op.drop_table("library_traffic")
    op.drop_index("ix_library_parts_file_id", table_name="library_parts")
    op.drop_table("library_parts")
    op.drop_index("ix_library_files_sha", table_name="library_files")
    op.drop_index("ix_library_files_status", table_name="library_files")
    op.drop_index("ix_library_files_job_id", table_name="library_files")
    op.drop_index("ix_library_files_library_id", table_name="library_files")
    op.drop_table("library_files")
    op.drop_index("ix_library_jobs_library_id", table_name="library_jobs")
    op.drop_table("library_jobs")
    op.drop_index("ix_libraries_destination_id", table_name="libraries")
    op.drop_index("ix_libraries_account_id", table_name="libraries")
    op.drop_table("libraries")
