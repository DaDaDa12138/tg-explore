"""media library: multiple external watch sources

Revision ID: 0005
Revises: 0004
Create Date: 2026-11-06 18:55:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

FILE_COLUMNS = (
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
    sa.Column("message_ids", sa.JSON(), nullable=True),
    sa.Column("parts_json", sa.JSON(), nullable=True),
    sa.Column("tg_file_id", sa.BigInteger(), nullable=True),
    sa.Column("tg_access_hash", sa.BigInteger(), nullable=True),
    sa.Column("tg_dc_id", sa.Integer(), nullable=True),
    sa.Column("mime", sa.String(length=128), server_default=sa.text("''"), nullable=False),
    sa.Column("verified_at", sa.DateTime(), nullable=True),
    sa.Column("uploaded_at", sa.DateTime(), nullable=True),
    sa.Column("watch_source_id", sa.Integer(), nullable=True),
    sa.Column("source_path", sa.String(length=2048), server_default=sa.text("''"), nullable=False),
    sa.Column("source_deleted_at", sa.DateTime(), nullable=True),
    sa.Column("cleanup_error", sa.Text(), server_default=sa.text("''"), nullable=False),
    sa.Column("created_at", sa.DateTime(), nullable=False),
    sa.Column("updated_at", sa.DateTime(), nullable=False),
    sa.ForeignKeyConstraint(["job_id"], ["library_jobs.id"], ondelete="SET NULL"),
    sa.ForeignKeyConstraint(["library_id"], ["libraries.id"], ondelete="CASCADE"),
    sa.ForeignKeyConstraint(["watch_source_id"], ["library_watch_sources.id"], ondelete="SET NULL"),
    sa.PrimaryKeyConstraint("id"),
    sa.UniqueConstraint("library_id", "rel_path", name="uq_library_files_path"),
)

OLD_FILE_COLUMNS = tuple(
    col
    for col in FILE_COLUMNS
    if isinstance(col, sa.Column)
    and col.name not in {"watch_source_id", "source_path", "source_deleted_at", "cleanup_error"}
) + (
    sa.ForeignKeyConstraint(["job_id"], ["library_jobs.id"], ondelete="SET NULL"),
    sa.ForeignKeyConstraint(["library_id"], ["libraries.id"], ondelete="CASCADE"),
    sa.PrimaryKeyConstraint("id"),
    sa.UniqueConstraint("library_id", "rel_path", name="uq_library_files_path"),
)


def _create_file_indexes() -> None:
    op.create_index("ix_library_files_library_id", "library_files", ["library_id"], unique=False)
    op.create_index("ix_library_files_job_id", "library_files", ["job_id"], unique=False)
    op.create_index("ix_library_files_status", "library_files", ["library_id", "status"], unique=False)
    op.create_index("ix_library_files_sha", "library_files", ["library_id", "sha256"], unique=False)


def upgrade() -> None:
    op.create_table(
        "library_watch_sources",
        sa.Column("id", sa.Integer(), nullable=False),
        sa.Column("library_id", sa.Integer(), nullable=False),
        sa.Column("path", sa.String(length=1024), nullable=False),
        sa.Column("label", sa.String(length=128), server_default=sa.text("''"), nullable=False),
        sa.Column("target_prefix", sa.String(length=1024), server_default=sa.text("''"), nullable=False),
        sa.Column("include_mode", sa.String(length=16), server_default=sa.text("'media'"), nullable=False),
        sa.Column("recursive", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("delete_after_upload", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("settle_seconds", sa.Integer(), server_default=sa.text("30"), nullable=False),
        sa.Column("enabled", sa.Boolean(), server_default=sa.text("1"), nullable=False),
        sa.Column("last_scan_at", sa.DateTime(), nullable=True),
        sa.Column("last_error", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(["library_id"], ["libraries.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("path"),
    )
    op.create_index(
        "ix_library_watch_sources_library_id",
        "library_watch_sources",
        ["library_id"],
        unique=False,
    )

    # The new columns must sit before created_at/updated_at to match the ORM;
    # SQLite's ADD COLUMN always appends, so rebuild the table once.
    op.create_table("library_files_new", *FILE_COLUMNS)
    op.execute(
        """
        INSERT INTO library_files_new (
            id, library_id, job_id, rel_path, name, ext, media_kind, size,
            mtime_ns, sha256, status, error, attempts, next_attempt_at,
            part_count, message_ids, parts_json, tg_file_id, tg_access_hash,
            tg_dc_id, mime, verified_at, uploaded_at, watch_source_id,
            source_path, source_deleted_at, cleanup_error, created_at, updated_at
        )
        SELECT
            id, library_id, job_id, rel_path, name, ext, media_kind, size,
            mtime_ns, sha256, status, error, attempts, next_attempt_at,
            part_count, message_ids, parts_json, tg_file_id, tg_access_hash,
            tg_dc_id, mime, verified_at, uploaded_at, NULL,
            '', NULL, '', created_at, updated_at
        FROM library_files
        """
    )
    op.drop_table("library_files")
    op.rename_table("library_files_new", "library_files")
    _create_file_indexes()
    op.create_index(
        "ix_library_files_watch_source_id",
        "library_files",
        ["watch_source_id"],
        unique=False,
    )

    # Preserve the one legacy inbox per library as an ordinary source. The old
    # columns stay in place for one release so a downgrade does not lose them.
    op.execute(
        """
        INSERT INTO library_watch_sources (
            library_id, path, label, target_prefix, include_mode,
            recursive, delete_after_upload, settle_seconds, enabled,
            last_scan_at, last_error, created_at, updated_at
        )
        SELECT
            l.id, l.watch_dir, 'Inbox', '', 'all',
            1, 1, 30, l.watch_enabled,
            NULL, '', l.created_at, l.updated_at
        FROM libraries AS l
        WHERE l.watch_dir <> ''
          AND NOT EXISTS (
              SELECT 1 FROM library_watch_sources AS s WHERE s.path = l.watch_dir
          )
        """
    )


def downgrade() -> None:
    op.create_table("library_files_old", *OLD_FILE_COLUMNS)
    op.execute(
        """
        INSERT INTO library_files_old (
            id, library_id, job_id, rel_path, name, ext, media_kind, size,
            mtime_ns, sha256, status, error, attempts, next_attempt_at,
            part_count, message_ids, parts_json, tg_file_id, tg_access_hash,
            tg_dc_id, mime, verified_at, uploaded_at, created_at, updated_at
        )
        SELECT
            id, library_id, job_id, rel_path, name, ext, media_kind, size,
            mtime_ns, sha256, status, error, attempts, next_attempt_at,
            part_count, message_ids, parts_json, tg_file_id, tg_access_hash,
            tg_dc_id, mime, verified_at, uploaded_at, created_at, updated_at
        FROM library_files
        """
    )
    op.drop_table("library_files")
    op.rename_table("library_files_old", "library_files")
    _create_file_indexes()
    op.drop_index("ix_library_watch_sources_library_id", table_name="library_watch_sources")
    op.drop_table("library_watch_sources")
