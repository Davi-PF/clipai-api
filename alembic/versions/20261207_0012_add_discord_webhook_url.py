"""Add discord_webhook_url column to users and collections

Revision ID: 20261207_0012
Revises: 20261203_0011
Create Date: 2026-12-07 15:25:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

# revision identifiers, used by Alembic.
revision: str = "20261207_0012"
down_revision: str | Sequence[str] | None = "20261203_0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add nullable discord_webhook_url column to users and collections."""
    op.add_column(
        "users",
        sa.Column("discord_webhook_url", sa.String(length=512), nullable=True),
    )
    op.add_column(
        "collections",
        sa.Column("discord_webhook_url", sa.String(length=512), nullable=True),
    )


def downgrade() -> None:
    """Drop discord_webhook_url column from collections and users."""
    op.drop_column("collections", "discord_webhook_url")
    op.drop_column("users", "discord_webhook_url")
