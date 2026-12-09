"""Pydantic v2 schemas for clip upload, detail, listing, and editing."""

import re
from datetime import datetime
from typing import Any, Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.schemas.user import enrich_user_payload

_RESOLUTION_DIMENSIONS_PATTERN = re.compile(r"^\s*(\d{2,5})\s*[xX\u00d7]\s*(\d{2,5})\s*\Z")

ClipPrivacy = Literal["public", "friends", "unlisted"]
ClipStatus = Literal["pending_upload", "ready", "failed"]
ClipSortOption = Literal["recent", "popular", "featured", "most_viewed"]
ClipPeriod = Literal["7d", "30d", "all"]


class TechnicalMetadataSchema(BaseModel):
    """Validated JSONB schema for clips.technical_metadata."""

    model_config = ConfigDict(from_attributes=True)

    codec: str = Field(default="unknown", max_length=32)
    container: str = Field(default="mp4", max_length=16)
    width: int = Field(default=1920, ge=160, le=3840)
    height: int = Field(default=1080, ge=160, le=2160)
    resolution_label: str = Field(default="1080p", max_length=16)
    fps: float = Field(default=60.0, ge=1.0, le=240.0)
    bitrate_kbps: int = Field(default=0, ge=0, le=200_000)
    audio_codec: str | None = Field(default=None, max_length=32)
    audio_channels: int | None = Field(default=None, ge=1, le=16)
    aspect_ratio: str = Field(default="16:9", max_length=16)
    mime_type: str | None = Field(default=None, max_length=30)


class UploadUrlRequest(BaseModel):
    """Payload for POST /api/v1/clips/upload-url."""

    title: str = Field(min_length=3, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    game_id: UUID | None = None
    privacy: ClipPrivacy = "public"
    tags: list[str] = Field(default_factory=list, max_length=10)
    video_mime_type: str = Field(min_length=1, max_length=30)
    video_size_bytes: int = Field(gt=0)
    duration_seconds: float = Field(ge=1.0, le=120.0)
    thumbnail_mime_type: str | None = Field(default=None, max_length=30)
    thumbnail_size_bytes: int | None = Field(default=None, gt=0)
    technical_metadata: TechnicalMetadataSchema = Field(default_factory=TechnicalMetadataSchema)

    @field_validator("title")
    @classmethod
    def validate_title(cls, value: str) -> str:
        """Strip whitespace and ensure minimum title length."""
        cleaned = value.strip()
        if len(cleaned) < 3:
            msg = "O título do clipe deve ter pelo menos 3 caracteres."
            raise ValueError(msg)
        return cleaned

    @field_validator("description")
    @classmethod
    def normalize_description(cls, value: str | None) -> str | None:
        """Strip whitespace or convert blank descriptions to None."""
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("video_mime_type", "thumbnail_mime_type")
    @classmethod
    def normalize_mime_type(cls, value: str | None) -> str | None:
        """Normalize MIME type strings to lowercase."""
        return value.strip().lower() if value else None


class PresignedUploadTarget(BaseModel):
    """Direct-to-R2 presigned PUT instruction for browser clients."""

    model_config = ConfigDict(from_attributes=True)

    url: str
    method: Literal["PUT"] = "PUT"
    headers: dict[str, str]


class UploadUrlResponse(BaseModel):
    """Response for POST /api/v1/clips/upload-url."""

    model_config = ConfigDict(from_attributes=True)

    clip_id: UUID
    slug: str
    status: ClipStatus
    expires_in: int
    video_upload: PresignedUploadTarget
    thumbnail_upload: PresignedUploadTarget | None = None


class ClipAuthorSummary(BaseModel):
    """Public author summary embedded in clip payloads."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    username: str
    display_name: str
    avatar_url: str | None = None
    discord_linked: bool = False
    discord_username: str | None = None
    is_2fa_enabled: bool = False
    has_password: bool = True

    @model_validator(mode="before")
    @classmethod
    def _resolve_author_fields(cls, data: Any) -> dict[str, Any]:
        return enrich_user_payload(data)


class ClipGameSummary(BaseModel):
    """Game summary embedded in clip payloads."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    name: str
    slug: str


class ClipSummaryResponse(BaseModel):
    """Clip card item returned in paginated listings."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    slug: str
    title: str
    privacy: ClipPrivacy
    video_url: str
    thumbnail_url: str | None
    file_size_bytes: int | None = None
    duration_seconds: float
    technical_metadata: TechnicalMetadataSchema | None = None
    views_count: int
    likes_count: int
    favorites_count: int
    is_liked: bool = False
    is_favorited: bool = False
    is_liked_by_me: bool = False
    is_favorited_by_me: bool = False
    is_top_highlight: bool = False
    author: ClipAuthorSummary
    game: ClipGameSummary | None
    tags: list[str]
    created_at: datetime


class ClipDetailResponse(BaseModel):
    """Full clip detail returned by GET /api/v1/clips/{slug} and confirm/update."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    slug: str
    title: str
    description: str | None
    status: ClipStatus
    privacy: ClipPrivacy
    video_url: str
    thumbnail_url: str | None
    file_size_bytes: int | None = None
    duration_seconds: float
    mime_type: str
    video_width: int | None = None
    video_height: int | None = None
    technical_metadata: TechnicalMetadataSchema | None = None
    views_count: int
    likes_count: int
    favorites_count: int
    is_liked: bool = False
    is_favorited: bool = False
    is_liked_by_me: bool = False
    is_favorited_by_me: bool = False
    author: ClipAuthorSummary
    game: ClipGameSummary | None
    tags: list[str]
    created_at: datetime
    updated_at: datetime


def resolve_owner_clip_metadata(
    *,
    clip_user_id: UUID,
    file_size_bytes: int,
    technical_metadata: dict[str, Any] | None,
    current_user_id: UUID | None,
) -> tuple[int | None, TechnicalMetadataSchema | None]:
    """Return file_size_bytes and technical_metadata only when requester owns the clip."""
    if current_user_id is None or current_user_id != clip_user_id:
        return None, None
    return file_size_bytes, TechnicalMetadataSchema.model_validate(technical_metadata or {})


def _parse_positive_int(value: Any) -> int | None:
    """Parse a strictly positive integer, rejecting booleans and invalid values."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value if value > 0 else None
    if isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
        return parsed if parsed > 0 else None
    return None


def extract_video_dimensions(
    technical_metadata: dict[str, Any] | None,
) -> tuple[int | None, int | None]:
    """Extract public video width/height from technical_metadata for OpenGraph tags."""
    if not isinstance(technical_metadata, dict) or not technical_metadata:
        return None, None

    width = _parse_positive_int(technical_metadata.get("width"))
    height = _parse_positive_int(technical_metadata.get("height"))
    if width is not None and height is not None:
        return width, height

    for key in ("resolution", "resolution_label"):
        raw_res = technical_metadata.get(key)
        if not isinstance(raw_res, str):
            continue
        match = _RESOLUTION_DIMENSIONS_PATTERN.fullmatch(raw_res)
        if match:
            parsed_w, parsed_h = int(match.group(1)), int(match.group(2))
            if parsed_w > 0 and parsed_h > 0:
                return parsed_w, parsed_h

    return width, height


class ClipLikeResponse(BaseModel):
    """Response for POST/DELETE /api/v1/clips/{clip_id}/like."""

    model_config = ConfigDict(from_attributes=True)

    clip_id: UUID
    liked: bool
    is_liked_by_me: bool
    likes_count: int


class ClipFavoriteResponse(BaseModel):
    """Response for POST/DELETE /api/v1/clips/{clip_id}/favorite."""

    model_config = ConfigDict(from_attributes=True)

    clip_id: UUID
    favorited: bool
    is_favorited_by_me: bool
    favorites_count: int


class ClipViewResponse(BaseModel):
    """Response for POST /api/v1/clips/{clip_id}/views (or /view)."""

    model_config = ConfigDict(from_attributes=True)

    clip_id: UUID
    views_count: int


class ClipUpdateRequest(BaseModel):
    """Payload for PATCH /api/v1/clips/{clip_id}."""

    title: str | None = Field(default=None, min_length=3, max_length=120)
    description: str | None = Field(default=None, max_length=1000)
    game_id: UUID | None = None
    privacy: ClipPrivacy | None = None
    tags: list[str] | None = Field(default=None, max_length=10)

    @field_validator("title")
    @classmethod
    def validate_optional_title(cls, value: str | None) -> str | None:
        """Strip whitespace and validate minimum title length when provided."""
        if value is None:
            return None
        cleaned = value.strip()
        if len(cleaned) < 3:
            msg = "O título do clipe deve ter pelo menos 3 caracteres."
            raise ValueError(msg)
        return cleaned


class ClipListParams(BaseModel):
    """Query parameters for GET /api/v1/clips."""

    q: str | None = Field(default=None, max_length=120)
    game: str | None = Field(default=None, max_length=120)
    game_id: UUID | None = None
    game_slug: str | None = Field(default=None, max_length=120)
    tag: str | None = Field(default=None, max_length=30)
    author: str | None = Field(default=None, max_length=30)
    mine: bool = False
    favorited: bool = False
    collection_id: UUID | None = None
    sort: ClipSortOption = "recent"
    period: ClipPeriod = "all"
    page: int = Field(default=1, ge=1)
    page_size: int = Field(default=20, ge=1, le=50)
