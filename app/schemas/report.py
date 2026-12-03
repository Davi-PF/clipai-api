"""Pydantic v2 schemas for user-submitted clip reports."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator

ReportReason = Literal["spam", "inappropriate_content", "harassment", "copyright", "other"]
ReportStatus = Literal["pending", "resolved", "dismissed"]


class ClipReportCreateRequest(BaseModel):
    """Payload for POST /api/v1/clips/{clip_id}/report."""

    reason: ReportReason
    description: str | None = Field(default=None, max_length=500)

    @field_validator("description")
    @classmethod
    def normalize_description(cls, value: str | None) -> str | None:
        """Trim optional description and convert blank strings to None."""
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None


class ClipReportCreateResponse(BaseModel):
    """Response for POST /api/v1/clips/{clip_id}/report."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    clip_id: UUID | None = None
    clip_title_snapshot: str
    clip_slug_snapshot: str
    reason: ReportReason
    description: str | None = None
    status: ReportStatus
    created_at: datetime
    message: str
