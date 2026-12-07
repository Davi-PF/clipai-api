"""Pydantic v2 schemas for Discord bot service-to-service endpoints."""

from datetime import datetime
from typing import Any
from uuid import UUID

from pydantic import BaseModel, ConfigDict, model_validator

from app.schemas.clip import ClipAuthorSummary, ClipGameSummary, ClipPrivacy
from app.schemas.user import enrich_user_payload


class BotLinkedUserSummary(BaseModel):
    """Minimal summary of the CLIPAÍ account linked to a Discord user."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    username: str
    display_name: str
    avatar_url: str | None = None
    discord_username: str | None = None

    @model_validator(mode="before")
    @classmethod
    def _resolve_user_fields(cls, data: Any) -> dict[str, Any]:
        return enrich_user_payload(data)


class BotRecentViewedClipItem(BaseModel):
    """Distinct ready clip recently watched by a linked Discord user."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    slug: str
    title: str
    privacy: ClipPrivacy
    video_url: str
    thumbnail_url: str | None
    duration_seconds: float
    views_count: int
    likes_count: int
    favorites_count: int
    author: ClipAuthorSummary
    game: ClipGameSummary | None
    tags: list[str]
    created_at: datetime
    watched_at: datetime


class BotRecentViewsResponse(BaseModel):
    """Response for GET /api/v1/bot/users/{discord_id}/recent-views."""

    model_config = ConfigDict(from_attributes=True)

    discord_id: str
    user: BotLinkedUserSummary
    items: list[BotRecentViewedClipItem]
    total: int
