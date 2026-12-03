"""Business logic service for user-submitted clip moderation reports."""

from uuid import UUID

from fastapi import status
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.models.user import User
from app.repositories.clip_repository import ClipRepository
from app.repositories.report_repository import ReportRepository
from app.schemas.report import ClipReportCreateRequest, ClipReportCreateResponse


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
        """Create a pending report for a ready clip, blocking self-reports and duplicates."""
        clip = await self._clip_repo.get_by_id(clip_id, load_relations=False)
        if clip is None or clip.status != "ready":
            raise AppError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="RESOURCE_NOT_FOUND",
                message="O clipe solicitado não foi encontrado.",
            )
        if clip.user_id == current_user.id:
            raise AppError(
                status_code=status.HTTP_400_BAD_REQUEST,
                code="BAD_REQUEST",
                message="Você não pode denunciar o seu próprio clipe.",
            )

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

        return ClipReportCreateResponse(
            id=report.id,
            clip_id=report.clip_id,
            clip_title_snapshot=report.clip_title_snapshot,
            clip_slug_snapshot=report.clip_slug_snapshot,
            reason=report.reason,  # type: ignore[arg-type]
            description=report.description,
            status=report.status,  # type: ignore[arg-type]
            created_at=report.created_at,
            message="Denúncia enviada com sucesso. Nossa equipe analisará o conteúdo.",
        )

    @staticmethod
    def _duplicate_report_error() -> AppError:
        return AppError(
            status_code=status.HTTP_409_CONFLICT,
            code="CONFLICT",
            message="Você já possui uma denúncia pendente para este clipe.",
        )
