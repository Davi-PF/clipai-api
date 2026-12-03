"""Administrative dashboard, analytics, and moderation HTTP router (/api/v1/admin)."""

from uuid import UUID

from fastapi import APIRouter, Depends, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.core.dependencies import get_admin_user
from app.models.user import User
from app.routers.clips import get_storage_service
from app.schemas.admin import (
    AdminAnalyticsResponse,
    AdminClipItemResponse,
    AdminClipPrivacyUpdateRequest,
    AdminOverviewResponse,
    AdminReportItemResponse,
    AdminReportReviewRequest,
    AdminReportStatusFilter,
    AdminUserItemResponse,
    AdminUserStatusUpdateRequest,
)
from app.schemas.analytics import AnalyticsPeriod
from app.schemas.clip import ClipPrivacy, ClipStatus
from app.schemas.common import PaginatedResponse
from app.services.admin_service import AdminService
from app.services.storage_service import StorageService

router = APIRouter(
    prefix="/admin",
    tags=["Admin"],
    dependencies=[Depends(get_admin_user)],
)


def get_admin_service(
    session: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    storage_service: StorageService = Depends(get_storage_service),
) -> AdminService:
    """Provide AdminService dependency."""
    return AdminService(
        session=session,
        storage_service=storage_service,
        public_base_url=settings.r2_public_base_url,
    )


@router.get(
    "/overview",
    response_model=AdminOverviewResponse,
    summary="Retorna KPIs consolidados em tempo real para o painel administrativo",
)
async def get_admin_overview(
    admin_service: AdminService = Depends(get_admin_service),
) -> AdminOverviewResponse:
    """Return live platform overview KPIs across users, clips, moderation, and system."""
    return await admin_service.get_overview()


@router.get(
    "/analytics",
    response_model=AdminAnalyticsResponse,
    summary="Retorna métricas globais da plataforma, série diária, jogos e top 10 criadores",
)
async def get_admin_analytics(
    period: AnalyticsPeriod = Query(default="30d"),
    admin_service: AdminService = Depends(get_admin_service),
) -> AdminAnalyticsResponse:
    """Return platform-wide analytics for the requested time period."""
    return await admin_service.get_analytics(period=period)


@router.get(
    "/reports",
    response_model=PaginatedResponse[AdminReportItemResponse],
    summary="Lista paginada da fila de denúncias de clipes",
)
async def list_admin_reports(
    report_status: AdminReportStatusFilter = Query(default="pending", alias="status"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=50),
    admin_service: AdminService = Depends(get_admin_service),
) -> PaginatedResponse[AdminReportItemResponse]:
    """List moderation reports filtered by status."""
    return await admin_service.list_reports(
        status_filter=report_status,
        page=page,
        page_size=page_size,
    )


@router.patch(
    "/reports/{report_id}",
    response_model=AdminReportItemResponse,
    summary="Julga uma denúncia pendente (descartar, ocultar ou excluir o clipe)",
)
async def review_admin_report(
    report_id: UUID,
    payload: AdminReportReviewRequest,
    admin_user: User = Depends(get_admin_user),
    admin_service: AdminService = Depends(get_admin_service),
) -> AdminReportItemResponse:
    """Apply a moderation decision to a pending report."""
    return await admin_service.review_report(report_id, payload, admin_user)


@router.get(
    "/clips",
    response_model=PaginatedResponse[AdminClipItemResponse],
    summary="Lista paginada global de clipes com contagem de denúncias pendentes",
)
async def list_admin_clips(
    q: str | None = Query(default=None, max_length=120),
    privacy: ClipPrivacy | None = Query(default=None),
    clip_status: ClipStatus | None = Query(default=None, alias="status"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=50),
    admin_service: AdminService = Depends(get_admin_service),
) -> PaginatedResponse[AdminClipItemResponse]:
    """List all platform clips with optional search, privacy, and status filters."""
    return await admin_service.list_clips(
        q=q,
        privacy=privacy,
        clip_status=clip_status,
        page=page,
        page_size=page_size,
    )


@router.patch(
    "/clips/{clip_id}/privacy",
    response_model=AdminClipItemResponse,
    summary="Altera forçadamente a privacidade de um clipe pela moderação",
)
async def update_admin_clip_privacy(
    clip_id: UUID,
    payload: AdminClipPrivacyUpdateRequest,
    admin_service: AdminService = Depends(get_admin_service),
) -> AdminClipItemResponse:
    """Forcefully update a clip's privacy setting."""
    return await admin_service.update_clip_privacy(clip_id, payload)


@router.delete(
    "/clips/{clip_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Exclui definitivamente um clipe do banco e do Cloudflare R2",
)
async def delete_admin_clip(
    clip_id: UUID,
    admin_user: User = Depends(get_admin_user),
    admin_service: AdminService = Depends(get_admin_service),
) -> None:
    """Permanently delete a clip and remove its R2 media objects."""
    await admin_service.delete_clip(clip_id, admin_user)


@router.get(
    "/users",
    response_model=PaginatedResponse[AdminUserItemResponse],
    summary="Lista paginada global de usuários com contagens de clipes e denúncias",
)
async def list_admin_users(
    q: str | None = Query(default=None, max_length=120),
    is_active: bool | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=50),
    admin_service: AdminService = Depends(get_admin_service),
) -> PaginatedResponse[AdminUserItemResponse]:
    """List all platform users with optional search and active filter."""
    return await admin_service.list_users(
        q=q,
        is_active=is_active,
        page=page,
        page_size=page_size,
    )


@router.patch(
    "/users/{user_id}/status",
    response_model=AdminUserItemResponse,
    summary="Suspende ou reativa a conta de um usuário (revogando refresh tokens ao suspender)",
)
async def update_admin_user_status(
    user_id: UUID,
    payload: AdminUserStatusUpdateRequest,
    admin_user: User = Depends(get_admin_user),
    admin_service: AdminService = Depends(get_admin_service),
) -> AdminUserItemResponse:
    """Suspend or reactivate a user account with admin protection guards."""
    return await admin_service.update_user_status(user_id, payload, admin_user)
