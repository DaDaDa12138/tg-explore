"""Per-version part rows and source identity on immutable file versions.

Revision ID: 0015
Revises: 0014
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("library_parts") as batch:
        batch.add_column(
            sa.Column("version_uuid", sa.String(64), nullable=False, server_default=sa.text("''"))
        )
        batch.drop_constraint("uq_library_parts_idx", type_="unique")
        batch.create_unique_constraint(
            "uq_library_parts_version_idx", ["file_id", "version_uuid", "idx"]
        )
    op.execute(
        "UPDATE library_parts SET version_uuid = COALESCE("
        "(SELECT version_uuid FROM library_files WHERE library_files.id = library_parts.file_id), '')"
    )
    op.create_table(
        "library_manifest_events",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("job_id", sa.Integer(), sa.ForeignKey("library_jobs.id", ondelete="CASCADE"), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("state", sa.String(16), nullable=False, server_default=sa.text("''")),
        sa.Column("uuid", sa.String(64), nullable=False, server_default=sa.text("''")),
        sa.Column("random_id", sa.BigInteger(), nullable=True),
        sa.Column("message_id", sa.Integer(), nullable=True),
        sa.Column("document_id", sa.BigInteger(), nullable=True),
        sa.Column("peer_id", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("document_dc_id", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("document_size", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("sha256", sa.String(64), nullable=False, server_default=sa.text("''")),
        sa.Column("size", sa.BigInteger(), nullable=False, server_default=sa.text("0")),
        sa.Column("source_hash", sa.String(64), nullable=False, server_default=sa.text("''")),
        sa.Column("error", sa.Text(), nullable=False, server_default=sa.text("''")),
        sa.Column("created_at", sa.DateTime(), nullable=False),
        sa.Column("updated_at", sa.DateTime(), nullable=False),
    )
    op.create_index("ix_library_manifest_events_job_id", "library_manifest_events", ["job_id"])
    with op.batch_alter_table("library_manifest_generations") as batch:
        batch.add_column(sa.Column("peer_id", sa.BigInteger(), nullable=False, server_default=sa.text("0")))
        batch.add_column(sa.Column("document_dc_id", sa.BigInteger(), nullable=False, server_default=sa.text("0")))
        batch.add_column(sa.Column("document_size", sa.BigInteger(), nullable=False, server_default=sa.text("0")))

    for table in (
        "library_files",
        "library_file_checks",
        "library_source_cleanups",
        "library_file_versions",
    ):
        with op.batch_alter_table(table) as batch:
            batch.add_column(
                sa.Column("source_ctime_ns", sa.BigInteger(), nullable=False, server_default=sa.text("0"))
            )

    with op.batch_alter_table("library_file_versions") as batch:
        batch.add_column(
            sa.Column("source_ino", sa.BigInteger(), nullable=False, server_default=sa.text("0"))
        )
        batch.add_column(
            sa.Column("source_dev", sa.BigInteger(), nullable=False, server_default=sa.text("0"))
        )
        batch.add_column(
            sa.Column("job_id", sa.Integer(), nullable=False, server_default=sa.text("0"))
        )


def downgrade() -> None:
    op.drop_index("ix_library_manifest_events_job_id", table_name="library_manifest_events")
    op.drop_table("library_manifest_events")
    with op.batch_alter_table("library_manifest_generations") as batch:
        batch.drop_column("document_size")
        batch.drop_column("document_dc_id")
        batch.drop_column("peer_id")
    for table in (
        "library_file_versions",
        "library_source_cleanups",
        "library_file_checks",
        "library_files",
    ):
        with op.batch_alter_table(table) as batch:
            batch.drop_column("source_ctime_ns")
    with op.batch_alter_table("library_file_versions") as batch:
        batch.drop_column("job_id")
        batch.drop_column("source_dev")
        batch.drop_column("source_ino")
    # The pre-version schema can only hold one part layout per file.  Keep the
    # current generation's parts; staging/failed generations are not readable
    # by the old code anyway.
    op.execute(
        "DELETE FROM library_parts WHERE version_uuid <> COALESCE("
        "(SELECT version_uuid FROM library_files WHERE library_files.id = library_parts.file_id), '')"
    )
    with op.batch_alter_table("library_parts") as batch:
        batch.drop_constraint("uq_library_parts_version_idx", type_="unique")
        batch.drop_column("version_uuid")
        batch.create_unique_constraint("uq_library_parts_idx", ["file_id", "idx"])
