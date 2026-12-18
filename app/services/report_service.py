"""Business logic service for user-submitted clip moderation reports."""

from typing import cast
from uuid import UUID

from fastapi import status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.core.privacy import are_friends
from app.models.report import ClipReport
from app.models.user import User
from app.repositories.clip_repository import ClipRepository
from app.repositories.report_repository import ReportRepository
from app.schemas.report import (
    ClipReportCreateRequest,
    ClipReportCreateResponse,
    ClipReportPublicResponse,
    ReportReason,
    ReportStatus,
)

CLIP_NOT_FOUND_MESSAGE = "O clipe solicitado não foi encontrado."


class ReportService:
    """Validates clip report rules and creates pending moderation reports."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session
        self._clip_repo = ClipRepository(session)
        self._report_repo = ReportRepository(session)

    async def create_clip_report(
        self,
        clip_id: UUID,
        payload: ClipReportCreateRequest,
        current_user: User,
    ) -> ClipReportCreateResponse:
        """Create a pending report (legacy /report payload with snapshot metadata)."""
        report = await self._create_report_record(clip_id, payload, current_user)
        return ClipReportCreateResponse(
            id=report.id,
            clip_id=report.clip_id,
            clip_title_snapshot=report.clip_title_snapshot,
            clip_slug_snapshot=report.clip_slug_snapshot,
            reason=cast(ReportReason, report.reason),
            description=report.description,
            status=cast(ReportStatus, report.status),
            created_at=report.created_at,
            message="Denúncia enviada com sucesso. Nossa equipe analisará o conteúdo.",
        )

    async def create_clip_report_public(
        self,
        clip_id: UUID,
        payload: ClipReportCreateRequest,
        current_user: User,
    ) -> ClipReportPublicResponse:
        """Create a pending report returning only safe public fields."""
        report = await self._create_report_record(clip_id, payload, current_user)
        return ClipReportPublicResponse(
            id=report.id,
            clip_id=report.clip_id,
            reason=cast(ReportReason, report.reason),
            description=report.description,
            status=cast(ReportStatus, report.status),
            created_at=report.created_at,
        )

    async def _create_report_record(
        self,
        clip_id: UUID,
        payload: ClipReportCreateRequest,
        current_user: User,
    ) -> ClipReport:
        """Validate clip existence/visibility, block self-reports and duplicates, and persist."""
        clip = await self._clip_repo.get_by_id(clip_id, load_relations=False)
        if clip is None or clip.status != "ready":
            raise self._clip_not_found_error()
        if clip.user_id == current_user.id:
            raise AppError(
                status_code=status.HTTP_400_BAD_REQUEST,
                code="BAD_REQUEST",
                message="Você não pode denunciar o próprio clipe.",
            )
        if clip.privacy == "friends" and not await are_friends(
            self._session, current_user.id, clip.user_id
        ):
            raise self._clip_not_found_error()

        already_pending = await self._report_repo.has_pending_report(
            reporter_id=current_user.id,
            clip_id=clip.id,
        )
        if already_pending:
            raise self._duplicate_report_error()

        try:
            report = await self._report_repo.create(
                clip_id=clip.id,
                reporter_id=current_user.id,
                clip_title_snapshot=clip.title,
                clip_slug_snapshot=clip.slug,
                reason=payload.reason,
                description=payload.description,
            )
            await self._session.commit()
        except IntegrityError as exc:
            await self._session.rollback()
            raise self._duplicate_report_error() from exc

        return report

    @staticmethod
    def _clip_not_found_error() -> AppError:
        return AppError(
            status_code=status.HTTP_404_NOT_FOUND,
            code="RESOURCE_NOT_FOUND",
            message=CLIP_NOT_FOUND_MESSAGE,
        )

    @staticmethod
    def _duplicate_report_error() -> AppError:
        return AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="CONFLICT",
            message="Você já possui uma denúncia pendente para este clipe.",
        )
