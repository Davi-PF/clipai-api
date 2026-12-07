"""Add is_admin to users and create clip_reports table

Revision ID: 20261203_0011
Revises: 20261203_0010
Create Date: 2026-12-03 15:40:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "20261203_0011"
down_revision: str | Sequence[str] | None = "20261203_0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Add users.is_admin flag and create clip_reports moderation table."""
    is_offline = context.is_offline_mode()
    inspector = None if is_offline else sa.inspect(op.get_bind())

    has_is_admin = (
        False
        if inspector is None
        else any(col["name"] == "is_admin" for col in inspector.get_columns("users"))
    )
    if not has_is_admin:
        op.add_column(
            "users",
            sa.Column(
                "is_admin",
                sa.Boolean(),
                nullable=False,
                server_default=sa.text("false"),
            ),
        )

    has_clip_reports = False if inspector is None else inspector.has_table("clip_reports")
    if not has_clip_reports:
        op.create_table(
            "clip_reports",
            sa.Column(
                "id",
                postgresql.UUID(as_uuid=True),
                server_default=sa.text("gen_random_uuid()"),
                nullable=False,
            ),
            sa.Column("clip_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("reporter_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("reviewed_by_id", postgresql.UUID(as_uuid=True), nullable=True),
            sa.Column("clip_title_snapshot", sa.String(length=120), nullable=False),
            sa.Column("clip_slug_snapshot", sa.String(length=32), nullable=False),
            sa.Column("reason", sa.String(length=40), nullable=False),
            sa.Column("description", sa.String(length=500), nullable=True),
            sa.Column(
                "status",
                sa.String(length=20),
                server_default=sa.text("'pending'"),
                nullable=False,
            ),
            sa.Column("resolution_note", sa.String(length=500), nullable=True),
            sa.Column("resolved_at", sa.DateTime(timezone=True), nullable=True),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.CheckConstraint(
                "reason IN ('spam', 'inappropriate_content', 'harassment', 'copyright', 'other')",
                name=op.f("ck_clip_reports_reason_valid"),
            ),
            sa.CheckConstraint(
                "status IN ('pending', 'resolved', 'dismissed')",
                name=op.f("ck_clip_reports_status_valid"),
            ),
            sa.ForeignKeyConstraint(
                ["clip_id"],
                ["clips.id"],
                name=op.f("fk_clip_reports_clip_id_clips"),
                ondelete="SET NULL",
            ),
            sa.ForeignKeyConstraint(
                ["reporter_id"],
                ["users.id"],
                name=op.f("fk_clip_reports_reporter_id_users"),
                ondelete="CASCADE",
            ),
            sa.ForeignKeyConstraint(
                ["reviewed_by_id"],
                ["users.id"],
                name=op.f("fk_clip_reports_reviewed_by_id_users"),
                ondelete="SET NULL",
            ),
            sa.PrimaryKeyConstraint("id", name=op.f("pk_clip_reports")),
        )
        op.create_index(
            "uq_clip_reports_pending_user_clip",
            "clip_reports",
            ["reporter_id", "clip_id"],
            unique=True,
            postgresql_where=sa.text("status = 'pending' AND clip_id IS NOT NULL"),
        )
        op.create_index(
            "ix_clip_reports_status_created",
            "clip_reports",
            ["status", sa.text("created_at DESC")],
            unique=False,
        )
        op.create_index(
            "ix_clip_reports_clip_id",
            "clip_reports",
            ["clip_id"],
            unique=False,
        )


def downgrade() -> None:
    """Drop clip_reports table and users.is_admin column."""
    op.drop_index("ix_clip_reports_clip_id", table_name="clip_reports")
    op.drop_index("ix_clip_reports_status_created", table_name="clip_reports")
    op.drop_index("uq_clip_reports_pending_user_clip", table_name="clip_reports")
    op.drop_table("clip_reports")
    op.drop_column("users", "is_admin")
