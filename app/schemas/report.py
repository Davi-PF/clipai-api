"""Pydantic v2 schemas for user-submitted clip reports."""

from datetime import datetime
from typing import Literal
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

ReportReason = Literal[
    "spam",
    "harassment",
    "hate_speech",
    "inappropriate_content",
    "copyright",
    "other",
]
ReportStatus = Literal["pending", "resolved", "dismissed"]

OTHER_DESCRIPTION_MIN_LENGTH = 5


class ClipReportCreateRequest(BaseModel):
    """Payload for POST /api/v1/clips/{clip_id}/reports (and legacy /report)."""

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

    @model_validator(mode="after")
    def validate_other_description(self) -> "ClipReportCreateRequest":
        """Require a meaningful description when reason is 'other'."""
        if self.reason == "other" and (
            self.description is None or len(self.description) < OTHER_DESCRIPTION_MIN_LENGTH
        ):
            raise ValueError(
                "Informe uma descrição com pelo menos 5 caracteres quando o motivo for 'other'."
            )
        return self


class ClipReportPublicResponse(BaseModel):
    """Safe response for POST /api/v1/clips/{clip_id}/reports without admin or user fields."""

    model_config = ConfigDict(from_attributes=True)

    id: UUID
    clip_id: UUID | None = None
    reason: ReportReason
    description: str | None = None
    status: ReportStatus
    created_at: datetime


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
