"""per-source completion mode for watch cleanup

Revision ID: 0009
Revises: 0008
"""

from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "library_watch_sources",
        sa.Column(
            "completion_mode",
            sa.String(length=16),
            nullable=False,
            server_default=sa.text("'settle'"),
        ),
    )


def downgrade() -> None:
    with op.batch_alter_table("library_watch_sources") as batch:
        batch.drop_column("completion_mode")
