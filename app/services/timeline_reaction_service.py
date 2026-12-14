"""Business logic service for clip timeline reactions."""

import math
from uuid import UUID

from fastapi import status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.core.privacy import are_friends, ensure_clip_viewable
from app.models.clip import Clip
from app.models.user import User
from app.repositories.clip_repository import ClipRepository
from app.repositories.timeline_reaction_repository import TimelineReactionRepository
from app.schemas.common import ErrorDetailItem
from app.schemas.timeline_reaction import (
    ClipTimelineReactionBucketResponse,
    ClipTimelineReactionsListResponse,
    ClipTimelineReactionToggleRequest,
    ClipTimelineReactionToggleResponse,
)


class TimelineReactionService:
    """Validates clip access/duration and manages timeline emoji reactions."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._clip_repo = ClipRepository(session)
        self._reaction_repo = TimelineReactionRepository(session)

    async def list_reactions(
        self,
        clip_id: UUID,
        *,
        current_user: User | None = None,
    ) -> ClipTimelineReactionsListResponse:
        """Return aggregated timeline reactions ordered by second ASC and count DESC."""
        clip = await self._get_readable_ready_clip(clip_id, current_user)
        buckets = await self._reaction_repo.list_aggregated(
            clip.id,
            current_user_id=current_user.id if current_user is not None else None,
        )
        items = [
            ClipTimelineReactionBucketResponse.model_validate(
                {
                    "timestampSeconds": bucket.timestamp_seconds,
                    "emoji": bucket.emoji,
                    "count": bucket.count,
                    "userReacted": bucket.user_reacted,
                }
            )
            for bucket in buckets
        ]
        total_count = sum(bucket.count for bucket in buckets)
        return ClipTimelineReactionsListResponse(
            clip_id=clip.id,
            total_count=total_count,
            items=items,
        )

    async def toggle_reaction(
        self,
        clip_id: UUID,
        payload: ClipTimelineReactionToggleRequest,
        *,
        current_user: User,
    ) -> ClipTimelineReactionToggleResponse:
        """Atomically toggle a user's emoji reaction at a validated clip timestamp."""
        clip = await self._get_readable_ready_clip(clip_id, current_user)

        if clip.duration_seconds is not None:
            max_second = math.ceil(clip.duration_seconds)
            if payload.timestamp_seconds > max_second:
                raise AppError(
                    status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
                    code="VALIDATION_ERROR",
                    message=(
                        f"O segundo informado ({payload.timestamp_seconds}s) "
                        f"excede a duração do clipe ({max_second}s)."
                    ),
                    details=[
                        ErrorDetailItem(
                            field="timestampSeconds",
                            message=f"O segundo deve ser menor ou igual a {max_second}.",
                        )
                    ],
                )

        active, count = await self._reaction_repo.toggle_reaction(
            clip_id=clip.id,
            user_id=current_user.id,
            timestamp_seconds=payload.timestamp_seconds,
            emoji=payload.emoji,
        )
        await self._session.commit()

        return ClipTimelineReactionToggleResponse(
            active=active,
            timestamp_seconds=payload.timestamp_seconds,
            emoji=payload.emoji,
            count=count,
        )

    async def _get_readable_ready_clip(
        self,
        clip_id: UUID,
        current_user: User | None,
    ) -> Clip:
        """Fetch ready clip by UUID and enforce clip privacy rules."""
        clip = await self._clip_repo.get_by_id(clip_id, load_relations=False)
        if clip is None or clip.status != "ready":
            raise AppError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="RESOURCE_NOT_FOUND",
                message="O clipe solicitado não foi encontrado.",
            )

        is_owner = current_user is not None and clip.user_id == current_user.id
        is_friend = (
            await are_friends(self._session, current_user.id, clip.user_id)
            if clip.privacy == "friends" and current_user is not None and not is_owner
            else False
        )
        ensure_clip_viewable(clip, current_user, is_friend=is_friend)
        return clip
