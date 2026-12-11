"""Create clip_timeline_reactions table

Revision ID: 20261211_0012
Revises: 20261203_0011
Create Date: 2026-12-11 13:30:00.000000
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op
from sqlalchemy.dialects import postgresql

# revision identifiers, used by Alembic.
revision: str = "20261211_0012"
down_revision: str | Sequence[str] | None = "20261203_0011"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    """Create clip_timeline_reactions table with composite uniqueness and lookup indexes."""
    is_offline = context.is_offline_mode()
    inspector = None if is_offline else sa.inspect(op.get_bind())

    has_table = (
        False if inspector is None else inspector.has_table("clip_timeline_reactions")
    )
    if not has_table:
        op.create_table(
            "clip_timeline_reactions",
            sa.Column(
                "id",
                postgresql.UUID(as_uuid=True),
                server_default=sa.text("gen_random_uuid()"),
                nullable=False,
            ),
            sa.Column("clip_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("user_id", postgresql.UUID(as_uuid=True), nullable=False),
            sa.Column("timestamp_seconds", sa.Integer(), nullable=False),
            sa.Column("emoji", sa.String(length=16), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(timezone=True),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.CheckConstraint(
                "timestamp_seconds >= 0",
                name=op.f("ck_clip_timeline_reactions_timestamp_seconds_non_negative"),
            ),
            sa.CheckConstraint(
                "emoji IN ('🔥', '💀', '😂', '🎯', '🤯', '👏', '👑', '😱', '😭', '💯')",
                name=op.f("ck_clip_timeline_reactions_emoji_valid"),
            ),
            sa.ForeignKeyConstraint(
                ["clip_id"],
                ["clips.id"],
                name=op.f("fk_clip_timeline_reactions_clip_id_clips"),
                ondelete="CASCADE",
            ),
            sa.ForeignKeyConstraint(
                ["user_id"],
                ["users.id"],
                name=op.f("fk_clip_timeline_reactions_user_id_users"),
                ondelete="CASCADE",
            ),
            sa.PrimaryKeyConstraint("id", name=op.f("pk_clip_timeline_reactions")),
            sa.UniqueConstraint(
                "clip_id",
                "user_id",
                "timestamp_seconds",
                "emoji",
                name="uq_clip_timeline_reactions_clip_user_ts_emoji",
            ),
        )
        op.create_index(
            "ix_clip_timeline_reactions_clip_id",
            "clip_timeline_reactions",
            ["clip_id"],
            unique=False,
        )
        op.create_index(
            "ix_clip_timeline_reactions_user_id",
            "clip_timeline_reactions",
            ["user_id"],
            unique=False,
        )
        op.create_index(
            "ix_clip_timeline_reactions_clip_ts_emoji",
            "clip_timeline_reactions",
            ["clip_id", "timestamp_seconds", "emoji"],
            unique=False,
        )


def downgrade() -> None:
    """Drop clip_timeline_reactions indexes and table."""
    op.drop_index(
        "ix_clip_timeline_reactions_clip_ts_emoji",
        table_name="clip_timeline_reactions",
    )
    op.drop_index(
        "ix_clip_timeline_reactions_user_id",
        table_name="clip_timeline_reactions",
    )
    op.drop_index(
        "ix_clip_timeline_reactions_clip_id",
        table_name="clip_timeline_reactions",
    )
    op.drop_table("clip_timeline_reactions")
