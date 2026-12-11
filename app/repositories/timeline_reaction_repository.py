"""SQLAlchemy 2.0 repository for clip timeline reactions."""

from dataclasses import dataclass
from uuid import UUID

from sqlalchemy import delete, func, literal, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.clip import ClipTimelineReaction

TIMELINE_REACTION_UNIQUE_CONSTRAINT = "uq_clip_timeline_reactions_clip_user_ts_emoji"


@dataclass(frozen=True, slots=True)
class TimelineReactionBucket:
    """Aggregated count and viewer state for a (timestamp_seconds, emoji) bucket."""

    timestamp_seconds: int
    emoji: str
    count: int
    user_reacted: bool


class TimelineReactionRepository:
    """Data access layer for clip_timeline_reactions aggregation and atomic toggle."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def list_aggregated(
        self,
        clip_id: UUID,
        *,
        current_user_id: UUID | None = None,
    ) -> list[TimelineReactionBucket]:
        """Aggregate timeline reactions per (second, emoji) ordered by second ASC, count DESC."""
        count_expr = func.count(ClipTimelineReaction.id)
        user_reacted_expr = (
            func.bool_or(ClipTimelineReaction.user_id == current_user_id)
            if current_user_id is not None
            else literal(False)
        )
        stmt = (
            select(
                ClipTimelineReaction.timestamp_seconds,
                ClipTimelineReaction.emoji,
                count_expr.label("reaction_count"),
                user_reacted_expr.label("user_reacted"),
            )
            .where(ClipTimelineReaction.clip_id == clip_id)
            .group_by(ClipTimelineReaction.timestamp_seconds, ClipTimelineReaction.emoji)
            .order_by(
                ClipTimelineReaction.timestamp_seconds.asc(),
                count_expr.desc(),
                ClipTimelineReaction.emoji.asc(),
            )
        )
        rows = (await self._session.execute(stmt)).all()
        return [
            TimelineReactionBucket(
                timestamp_seconds=int(timestamp_seconds),
                emoji=str(emoji),
                count=int(reaction_count),
                user_reacted=bool(user_reacted),
            )
            for timestamp_seconds, emoji, reaction_count, user_reacted in rows
        ]

    async def toggle_reaction(
        self,
        *,
        clip_id: UUID,
        user_id: UUID,
        timestamp_seconds: int,
        emoji: str,
    ) -> tuple[bool, int]:
        """Atomically remove an existing reaction or insert a new one, returning (active, count)."""
        delete_stmt = (
            delete(ClipTimelineReaction)
            .where(
                ClipTimelineReaction.clip_id == clip_id,
                ClipTimelineReaction.user_id == user_id,
                ClipTimelineReaction.timestamp_seconds == timestamp_seconds,
                ClipTimelineReaction.emoji == emoji,
            )
            .returning(ClipTimelineReaction.id)
        )
        deleted_id = (await self._session.execute(delete_stmt)).scalar_one_or_none()
        if deleted_id is not None:
            active = False
        else:
            insert_stmt = (
                pg_insert(ClipTimelineReaction)
                .values(
                    clip_id=clip_id,
                    user_id=user_id,
                    timestamp_seconds=timestamp_seconds,
                    emoji=emoji,
                )
                .on_conflict_do_nothing(constraint=TIMELINE_REACTION_UNIQUE_CONSTRAINT)
            )
            await self._session.execute(insert_stmt)
            active = True

        await self._session.flush()

        count_stmt = select(func.count(ClipTimelineReaction.id)).where(
            ClipTimelineReaction.clip_id == clip_id,
            ClipTimelineReaction.timestamp_seconds == timestamp_seconds,
            ClipTimelineReaction.emoji == emoji,
        )
        count = int((await self._session.execute(count_stmt)).scalar_one())
        return active, count
