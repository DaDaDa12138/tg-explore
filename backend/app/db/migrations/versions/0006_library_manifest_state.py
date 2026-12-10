"""media library: track manifest publication per job

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-09 21:40:00.000000

"""
from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.add_column(
        "library_jobs",
        sa.Column("manifest_state", sa.String(length=16), server_default=sa.text("'none'"), nullable=False),
    )
    op.add_column(
        "library_jobs",
        sa.Column("manifest_attempts", sa.Integer(), server_default=sa.text("0"), nullable=False),
    )


def downgrade() -> None:
    with op.batch_alter_table("library_jobs") as batch:
        batch.drop_column("manifest_attempts")
        batch.drop_column("manifest_state")
