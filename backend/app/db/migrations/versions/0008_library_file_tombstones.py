"""library file tombstones for logical delete

Revision ID: 0008
Revises: 0007
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("library_files", sa.Column("deleted_at", sa.DateTime(), nullable=True))
    op.create_index("ix_library_files_deleted_at", "library_files", ["deleted_at"])


def downgrade() -> None:
    op.drop_index("ix_library_files_deleted_at", table_name="library_files")
    with op.batch_alter_table("library_files") as batch:
        batch.drop_column("deleted_at")
