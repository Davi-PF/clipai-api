"""Pydantic v2 request and response schemas for /api/v1/admin endpoints."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator

from app.schemas.analytics import AnalyticsPeriod, GameAnalyticsItem
from app.schemas.clip import ClipGameSummary, ClipPrivacy, ClipStatus
from app.schemas.report import ReportReason, ReportStatus

AdminReportStatusFilter = Literal["pending", "resolved", "dismissed", "all"]
AdminReportAction = Literal["dismiss", "resolve_hide_clip", "resolve_delete_clip"]
AdminUserReportDirection = Literal["made", "received"]


class AdminUsersOverview(BaseModel):
    """Aggregated platform user KPIs for the admin dashboard."""

    model_config = ConfigDict(from_attributes=True)

    total: int
    active: int
    suspended: int
    verified: int
    with_2fa: int
    with_discord: int
    new_last_24h: int


class AdminClipsOverview(BaseModel):
    """Aggregated platform clip and storage KPIs for the admin dashboard."""

    model_config = ConfigDict(from_attributes=True)

    total: int
    ready: int
    pending_upload: int
    failed: int
    new_last_24h: int
    total_storage_bytes: int


class AdminModerationOverview(BaseModel):
    """Moderation queue counts for the admin dashboard."""

    model_config = ConfigDict(from_attributes=True)

    pending_reports_count: int


class AdminSystemOverview(BaseModel):
    """Live API and database health indicators for the admin dashboard."""

    model_config = ConfigDict(from_attributes=True)

    api_status: Literal["ok", "degraded"]
    database: Literal["connected", "disconnected"]


class AdminOverviewResponse(BaseModel):
    """Consolidated response for GET /api/v1/admin/overview."""

    model_config = ConfigDict(from_attributes=True)

    users: AdminUsersOverview
    clips: AdminClipsOverview
    moderation: AdminModerationOverview
    system: AdminSystemOverview


class AdminAnalyticsSummary(BaseModel):
    """Global platform engagement and retention KPIs for a time window."""

    model_config = ConfigDict(from_attributes=True)

    new_users: int
    new_clips: int
    total_views: int
    total_likes: int
    total_favorites: int
    avg_retention_pct: float
    completion_rate_pct: float


class AdminDailySeriesPoint(BaseModel):
    """Single UTC calendar day entry in the platform-wide daily trend chart."""

    model_config = ConfigDict(from_attributes=True)

    date: str
    new_users: int
    new_clips: int
    views: int


class AdminTopCreatorItem(BaseModel):
    """Top creator performance entry for GET /api/v1/admin/analytics."""

    model_config = ConfigDict(from_attributes=True)

    user_id: UUID
    username: str
    display_name: str
    avatar_url: str | None = None
    clips_count: int
    total_views: int
    total_likes: int


class AdminAnalyticsResponse(BaseModel):
    """Response for GET /api/v1/admin/analytics."""

    model_config = ConfigDict(from_attributes=True)

    period: AnalyticsPeriod
    summary: AdminAnalyticsSummary
    daily_series: list[AdminDailySeriesPoint]
    by_game: list[GameAnalyticsItem]
    top_creators: list[AdminTopCreatorItem]


class AdminUserBrief(BaseModel):
    """Compact user representation for reporters, reviewers, and clip authors."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    username: str
    display_name: str
    avatar_url: str | None = None


class AdminReportClipSummary(BaseModel):
    """Current clip state embedded in a moderation report (null if deleted)."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    slug: str
    title: str
    video_url: str
    thumbnail_url: str | None = None
    privacy: ClipPrivacy
    author: AdminUserBrief


class AdminReportItemResponse(BaseModel):
    """Detailed moderation report item returned by GET/PATCH /api/v1/admin/reports."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    clip_id: UUID | None = None
    clip_title_snapshot: str
    clip_slug_snapshot: str
    reason: ReportReason
    description: str | None = None
    status: ReportStatus
    resolution_note: str | None = None
    resolved_at: datetime | None = None
    created_at: datetime
    updated_at: datetime
    clip: AdminReportClipSummary | None = None
    reporter: AdminUserBrief
    reviewed_by: AdminUserBrief | None = None


class AdminReportReviewRequest(BaseModel):
    """Payload for PATCH /api/v1/admin/reports/{report_id}."""

    action: AdminReportAction
    resolution_note: str | None = Field(default=None, max_length=500)

    @field_validator("resolution_note")
    @classmethod
    def normalize_resolution_note(cls, value: str | None) -> str | None:
        """Trim optional resolution note and convert blank strings to None."""
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class AdminClipItemResponse(BaseModel):
    """Global clip row returned by GET /api/v1/admin/clips and privacy update."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    slug: str
    title: str
    status: ClipStatus
    privacy: ClipPrivacy
    video_url: str
    thumbnail_url: str | None = None
    file_size_bytes: int
    duration_seconds: float
    views_count: int
    likes_count: int
    favorites_count: int
    pending_reports_count: int
    author: AdminUserBrief
    game: ClipGameSummary | None = None
    created_at: datetime
    updated_at: datetime


class AdminClipPrivacyUpdateRequest(BaseModel):
    """Payload for PATCH /api/v1/admin/clips/{clip_id}/privacy."""

    privacy: ClipPrivacy


class AdminUserItemResponse(BaseModel):
    """User account row returned by GET /api/v1/admin/users and status update."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    username: str
    email: EmailStr
    display_name: str
    avatar_url: str | None = None
    is_active: bool
    is_email_verified: bool
    is_2fa_enabled: bool
    is_admin: bool
    discord_linked: bool
    discord_username: str | None = None
    clips_count: int
    reports_count: int
    created_at: datetime


class AdminUserStatusUpdateRequest(BaseModel):
    """Payload for PATCH /api/v1/admin/users/{user_id}/status."""

    is_active: bool


class AdminUserMetricsProfile(BaseModel):
    """Basic safe profile summary returned alongside on-demand user metrics."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    username: str
    display_name: str
    avatar_url: str | None = None
    is_admin: bool
    is_active: bool
    created_at: datetime


class AdminUserMetricsResponse(BaseModel):
    """SQL-aggregated profile KPIs for GET /api/v1/admin/users/{user_id}/metrics."""

    model_config = ConfigDict(from_attributes=True)

    user: AdminUserMetricsProfile
    clips_count: int
    total_views: int
    avg_views_per_clip: float
    total_likes_received: int
    total_favorites_received: int
    collections_count: int
    storage_bytes: int
    total_duration_seconds: float
    last_clip_at: datetime | None = None
    reports_made_count: int
    reports_received_count: int
    reports_received_pending_count: int


class AdminUserReportCounterpart(BaseModel):
    """Minimal counterpart profile (reporter for 'received', clip author for 'made')."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    username: str
    avatar_url: str | None = None


class AdminUserReportItemResponse(BaseModel):
    """Report entry returned by GET /api/v1/admin/users/{user_id}/reports."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    direction: AdminUserReportDirection
    reason: ReportReason
    description: str | None = None
    status: ReportStatus
    target_type: Literal["clip"] = "clip"
    target_id: UUID | None = None
    target_title: str
    counterpart: AdminUserReportCounterpart | None = None
    created_at: datetime
    resolved_at: datetime | None = None


class AdminStepUpRequest(BaseModel):
    """Payload for POST /api/v1/admin/step-up containing a 6-digit TOTP code."""

    code: str = Field(min_length=6, max_length=6, pattern=r"^\d{6}$")

    @field_validator("code", mode="before")
    @classmethod
    def strip_code(cls, value: object) -> object:
        """Trim surrounding whitespace before validating the 6-digit TOTP string."""
        if isinstance(value, str):
            return value.strip()
        return value


class AdminStepUpResponse(BaseModel):
    """CamelCase response for POST /api/v1/admin/step-up and /step-up/refresh."""

    model_config = ConfigDict(populate_by_name=True)

    step_up_token: str = Field(alias="stepUpToken")
    expires_in_seconds: int = Field(alias="expiresInSeconds")
    expires_at: datetime = Field(alias="expiresAt")
