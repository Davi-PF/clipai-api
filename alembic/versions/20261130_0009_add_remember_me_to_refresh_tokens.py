"""Add remember_me column to refresh_tokens

Revision ID: 20261130_0009
Revises: 20261127_0008
Create Date: 2026-11-30 16:55:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261130_0009"
down_revision: str | Sequence[str] | None = "20261127_0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add remember_me boolean flag to refresh_tokens."""
    op.add_column(
        "refresh_tokens",
        sa.Column(
            "remember_me",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
    )


def downgrade() -> None:
    """Remove remember_me column from refresh_tokens."""
    op.drop_column("refresh_tokens", "remember_me")
