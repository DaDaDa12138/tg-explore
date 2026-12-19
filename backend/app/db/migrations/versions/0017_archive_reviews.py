"""Persist human archive reviews and bounded quarantine retry metadata.

Revision ID: 0017
Revises: 0016
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "library_quarantine_intents",
        sa.Column("retry_count", sa.Integer(), nullable=False, server_default=sa.text("0")),
    )
    op.add_column("library_quarantine_intents", sa.Column("next_retry_at", sa.DateTime(), nullable=True))
    op.add_column(
        "library_quarantine_intents",
        sa.Column("last_error", sa.Text(), nullable=False, server_default=sa.text("''")),
    )
    op.create_table(
        "library_archive_reviews",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("library_id", sa.Integer(), sa.ForeignKey("libraries.id", ondelete="CASCADE"), nullable=False),
        sa.Column("file_id", sa.Integer(), sa.ForeignKey("library_files.id", ondelete="CASCADE"), nullable=False),
        sa.Column("issue_key", sa.String(160), nullable=False),
        sa.Column("target_kind", sa.String(24), nullable=False),
        sa.Column("version_uuid", sa.String(64), nullable=False, server_default=sa.text("''")),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("note", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("evidence_fingerprint", sa.String(64), nullable=False),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("reviewer_id", sa.Integer(), nullable=True),
        sa.Column("reviewer_name", sa.String(128), nullable=False, server_default=sa.text("''")),
        sa.Column("reviewed_at", sa.DateTime(), nullable=True),
        sa.Column("reopened_at", sa.DateTime(), nullable=True),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
        sa.UniqueConstraint("file_id", "issue_key", name="uq_archive_review_target"),
    )
    op.create_index("ix_library_archive_reviews_library_id", "library_archive_reviews", ["library_id"])
    op.create_index("ix_library_archive_reviews_file_id", "library_archive_reviews", ["file_id"])
    op.create_table(
        "library_archive_review_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column(
            "review_id",
            sa.Integer(),
            sa.ForeignKey("library_archive_reviews.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("library_id", sa.Integer(), nullable=False),
        sa.Column("file_id", sa.Integer(), nullable=False),
        sa.Column("issue_key", sa.String(160), nullable=False),
        sa.Column("action", sa.String(16), nullable=False),
        sa.Column("status", sa.String(24), nullable=False),
        sa.Column("note", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("evidence_fingerprint", sa.String(64), nullable=False, server_default=sa.text("''")),
        sa.Column("revision", sa.Integer(), nullable=False, server_default=sa.text("1")),
        sa.Column("reviewer_id", sa.Integer(), nullable=True),
        sa.Column("reviewer_name", sa.String(128), nullable=False, server_default=sa.text("''")),
        sa.Column("created_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_library_archive_review_events_review_id", "library_archive_review_events", ["review_id"])
    op.create_index("ix_library_archive_review_events_library_id", "library_archive_review_events", ["library_id"])
    op.create_index("ix_library_archive_review_events_file_id", "library_archive_review_events", ["file_id"])


def downgrade() -> None:
    op.drop_index("ix_library_archive_review_events_file_id", table_name="library_archive_review_events")
    op.drop_index("ix_library_archive_review_events_library_id", table_name="library_archive_review_events")
    op.drop_index("ix_library_archive_review_events_review_id", table_name="library_archive_review_events")
    op.drop_table("library_archive_review_events")
    op.drop_index("ix_library_archive_reviews_file_id", table_name="library_archive_reviews")
    op.drop_index("ix_library_archive_reviews_library_id", table_name="library_archive_reviews")
    op.drop_table("library_archive_reviews")
    op.drop_column("library_quarantine_intents", "last_error")
    op.drop_column("library_quarantine_intents", "next_retry_at")
    op.drop_column("library_quarantine_intents", "retry_count")
