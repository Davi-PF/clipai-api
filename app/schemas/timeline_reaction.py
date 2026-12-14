"""Pydantic v2 schemas for clip timeline reactions (/api/v1/clips/{clip_id}/timeline-reactions)."""

from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field

ALLOWED_TIMELINE_EMOJIS: tuple[str, ...] = (
    "🔥",
    "💀",
    "😂",
    "🎯",
    "🤯",
    "👏",
    "👑",
    "😱",
    "😭",
    "💯",
)
TimelineReactionEmoji = Literal["🔥", "💀", "😂", "🎯", "🤯", "👏", "👑", "😱", "😭", "💯"]
TIMESTAMP_SECONDS_ALIAS = "timestampSeconds"


class ClipTimelineReactionToggleRequest(BaseModel):
    """Payload for POST /api/v1/clips/{clip_id}/timeline-reactions."""

    model_config = ConfigDict(populate_by_name=True)

    timestamp_seconds: int = Field(alias=TIMESTAMP_SECONDS_ALIAS, ge=0)
    emoji: TimelineReactionEmoji


class ClipTimelineReactionBucketResponse(BaseModel):
    """Aggregated reaction count for a single (timestampSeconds, emoji) pair."""

    model_config = ConfigDict(populate_by_name=True)

    timestamp_seconds: int = Field(alias=TIMESTAMP_SECONDS_ALIAS)
    emoji: TimelineReactionEmoji
    count: int
    user_reacted: bool = Field(alias="userReacted")


class ClipTimelineReactionsListResponse(BaseModel):
    """Response for GET /api/v1/clips/{clip_id}/timeline-reactions."""

    model_config = ConfigDict(populate_by_name=True)

    clip_id: UUID = Field(alias="clipId")
    total_count: int = Field(alias="totalCount")
    items: list[ClipTimelineReactionBucketResponse]


class ClipTimelineReactionToggleResponse(BaseModel):
    """Response for POST /api/v1/clips/{clip_id}/timeline-reactions."""

    model_config = ConfigDict(populate_by_name=True)

    active: bool
    timestamp_seconds: int = Field(alias=TIMESTAMP_SECONDS_ALIAS)
    emoji: TimelineReactionEmoji
    count: int
