"""Business logic service for Discord bot service-to-service endpoints."""

from datetime import datetime

from fastapi import status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.models.clip import Clip
from app.repositories.telemetry_repository import TelemetryRepository
from app.repositories.user_repository import UserRepository
from app.schemas.bot import (
    BotLinkedUserSummary,
    BotRecentViewedClipItem,
    BotRecentViewsResponse,
)
from app.schemas.clip import ClipAuthorSummary, ClipGameSummary
from app.services.storage_service import StorageService


class BotService:
    """Handles read-only integrations requested by the official CLIPAÍ Discord bot."""

    def __init__(
        self,
        session: AsyncSession,
        storage_service: StorageService,
    ) -> None:
        self._session = session
        self._storage = storage_service
        self._user_repo = UserRepository(session)
        self._telemetry_repo = TelemetryRepository(session)

    async def get_recent_views_by_discord_id(
        self,
        discord_id: str,
        *,
        limit: int = 10,
    ) -> BotRecentViewsResponse:
        """Return recent distinct ready clips watched by the user linked to discord_id."""
        cleaned_id = discord_id.strip()
        user = await self._user_repo.get_by_discord_id(cleaned_id)
        if user is None or not user.is_active:
            raise AppError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="RESOURCE_NOT_FOUND",
                message="Nenhuma conta CLIPAÍ vinculada a este usuário do Discord foi encontrada.",
            )

        rows = await self._telemetry_repo.list_recent_viewed_clips_by_viewer(
            user.id,
            limit=limit,
        )
        items = [self._to_recent_viewed_item(clip, watched_at) for clip, watched_at in rows]
        return BotRecentViewsResponse(
            discord_id=cleaned_id,
            user=BotLinkedUserSummary.model_validate(user),
            items=items,
            total=len(items),
        )

    def _to_recent_viewed_item(
        self,
        clip: Clip,
        watched_at: datetime,
    ) -> BotRecentViewedClipItem:
        return BotRecentViewedClipItem(
            id=clip.id,
            slug=clip.slug,
            title=clip.title,
            privacy=clip.privacy,  # type: ignore[arg-type]
            video_url=self._storage.build_public_url(clip.video_object_key),
            thumbnail_url=(
                self._storage.build_public_url(clip.thumbnail_object_key)
                if clip.thumbnail_object_key
                else None
            ),
            duration_seconds=float(clip.duration_seconds),
            views_count=clip.views_count,
            likes_count=clip.likes_count,
            favorites_count=clip.favorites_count,
            author=ClipAuthorSummary.model_validate(clip.author),
            game=ClipGameSummary.model_validate(clip.game) if clip.game else None,
            tags=[tag.slug for tag in clip.tags],
            created_at=clip.created_at,
            watched_at=watched_at,
        )
