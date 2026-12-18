"""SQLAlchemy 2.0 ORM model for clip moderation reports (clip_reports)."""

from datetime import datetime
from typing import TYPE_CHECKING
from uuid import UUID, uuid4

import sqlalchemy as sa
from sqlalchemy import CheckConstraint, DateTime, ForeignKey, Index, String, desc
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column, relationship

from app.models.base import Base, TimestampMixin

if TYPE_CHECKING:
    from app.models.clip import Clip
    from app.models.user import User


class ClipReport(TimestampMixin, Base):
    """User-submitted moderation report targeting a ready clip."""

    __tablename__ = "clip_reports"
    __table_args__ = (
        CheckConstraint(
            "reason IN ('spam', 'harassment', 'hate_speech', "
            "'inappropriate_content', 'copyright', 'other')",
            name="reason_valid",
        ),
        CheckConstraint(
            "status IN ('pending', 'resolved', 'dismissed')",
            name="status_valid",
        ),
        Index(
            "uq_clip_reports_pending_user_clip",
            "reporter_id",
            "clip_id",
            unique=True,
            postgresql_where=sa.text("status = 'pending' AND clip_id IS NOT NULL"),
        ),
        Index("ix_clip_reports_status_created", "status", desc("created_at")),
        Index("ix_clip_reports_clip_id", "clip_id"),
        Index("ix_clip_reports_reporter_id", "reporter_id"),
        Index("ix_clip_reports_created_at", desc("created_at")),
    )

    id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        primary_key=True,
        default=uuid4,
        server_default=sa.text("gen_random_uuid()"),
    )
    clip_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("clips.id", ondelete="SET NULL"),
        nullable=True,
    )
    reporter_id: Mapped[UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    reviewed_by_id: Mapped[UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="SET NULL"),
        nullable=True,
    )
    clip_title_snapshot: Mapped[str] = mapped_column(String(120), nullable=False)
    clip_slug_snapshot: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(String(40), nullable=False)
    description: Mapped[str | None] = mapped_column(String(500), nullable=True)
    status: Mapped[str] = mapped_column(
        String(20),
        nullable=False,
        default="pending",
        server_default=sa.text("'pending'"),
    )
    resolution_note: Mapped[str | None] = mapped_column(String(500), nullable=True)
    resolved_at: Mapped[datetime | None] = mapped_column(
        DateTime(timezone=True),
        nullable=True,
    )

    clip: Mapped["Clip | None"] = relationship(foreign_keys=[clip_id])
    reporter: Mapped["User"] = relationship(foreign_keys=[reporter_id])
    reviewed_by: Mapped["User | None"] = relationship(foreign_keys=[reviewed_by_id])
