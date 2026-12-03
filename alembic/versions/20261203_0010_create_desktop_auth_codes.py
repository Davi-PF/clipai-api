"""Create desktop_auth_codes table

Revision ID: 20261203_0010
Revises: 20261130_0009
Create Date: 2026-12-03 17:45:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "20261203_0010"
down_revision: str | Sequence[str] | None = "20261130_0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create desktop_auth_codes table and lookup indexes."""
    op.create_table(
        "desktop_auth_codes",
        sa.Column(
            "id",
            postgresql.UUID(as_uuid=True),
            server_default=sa.text("gen_random_uuid()"),
            nullable=False,
        ),
        sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("code_hash", sa.String(length=64), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("now()"),
            nullable=False,
        ),
        sa.ForeignKeyConstraint(
            ["user_id"],
            ["users.id"],
            name=op.f("fk_desktop_auth_codes_user_id_users"),
            ondelete="CASCADE",
        ),
        sa.PrimaryKeyConstraint("id", name=op.f("pk_desktop_auth_codes")),
    )
    op.create_index(
        "ix_desktop_auth_codes_code_hash",
        "desktop_auth_codes",
        ["code_hash"],
        unique=True,
    )
    op.create_index(
        "ix_desktop_auth_codes_user_id",
        "desktop_auth_codes",
        ["user_id"],
        unique=False,
    )


def downgrade() -> None:
    """Drop desktop_auth_codes table and indexes."""
    op.drop_index("ix_desktop_auth_codes_user_id", table_name="desktop_auth_codes")
    op.drop_index("ix_desktop_auth_codes_code_hash", table_name="desktop_auth_codes")
    op.drop_table("desktop_auth_codes")
