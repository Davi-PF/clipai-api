"""Administrative dashboard, analytics, and moderation HTTP router (/api/v1/admin)."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Header, Query, status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.core.dependencies import ADMIN_STEP_UP_HEADER, get_admin_user, require_admin_step_up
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
    AdminStepUpRequest,
    AdminStepUpResponse,
    AdminUserItemResponse,
    AdminUserMetricsResponse,
    AdminUserReportDirection,
    AdminUserReportItemResponse,
    AdminUserStatusUpdateRequest,
)
from app.schemas.analytics import AnalyticsPeriod
from app.schemas.clip import ClipPrivacy, ClipStatus
from app.schemas.common import PaginatedResponse
from app.schemas.report import ReportStatus
from app.services.admin_service import AdminService
from app.services.storage_service import StorageService

router = APIRouter(
    prefix="/admin",
    tags=["Admin"],
    dependencies=[Depends(get_admin_user)],
)

protected_router = APIRouter(
    dependencies=[Depends(require_admin_step_up)],
)


def get_admin_service(
    session: Annotated[AsyncSession, Depends(get_db)],
    settings: Annotated[Settings, Depends(get_settings)],
    storage_service: Annotated[StorageService, Depends(get_storage_service)],
) -> AdminService:
    """Provide AdminService dependency."""
    return AdminService(
        session=session,
        storage_service=storage_service,
        public_base_url=settings.r2_public_base_url,
        settings=settings,
    )


AdminUserDep = Annotated[User, Depends(get_admin_user)]
AdminServiceDep = Annotated[AdminService, Depends(get_admin_service)]


@router.post(
    "/step-up",
    summary="Valida código TOTP 2FA do administrador e emite token step-up de 30 segundos",
)
def verify_admin_step_up(
    payload: AdminStepUpRequest,
    admin_user: AdminUserDep,
    admin_service: AdminServiceDep,
) -> AdminStepUpResponse:
    """Validate 6-digit TOTP code and issue a 30-second admin step-up JWT."""
    return admin_service.verify_step_up(admin_user, payload)


@router.post(
    "/step-up/refresh",
    summary="Renova o token step-up administrativo ativo por mais 30 segundos",
)
def refresh_admin_step_up(
    admin_user: AdminUserDep,
    admin_service: AdminServiceDep,
    x_admin_step_up: Annotated[str | None, Header(alias=ADMIN_STEP_UP_HEADER)] = None,
) -> AdminStepUpResponse:
    """Validate an active X-Admin-Step-Up JWT and issue a renewed 30-second token."""
    return admin_service.refresh_step_up(admin_user, x_admin_step_up)


@protected_router.get(
    "/overview",
    summary="Retorna KPIs consolidados em tempo real para o painel administrativo",
)
async def get_admin_overview(
    admin_service: AdminServiceDep,
) -> AdminOverviewResponse:
    """Return live platform overview KPIs across users, clips, moderation, and system."""
    return await admin_service.get_overview()


@protected_router.get(
    "/analytics",
    summary="Retorna métricas globais da plataforma, série diária, jogos e top 10 criadores",
)
async def get_admin_analytics(
    admin_service: AdminServiceDep,
    period: AnalyticsPeriod = Query(default="30d"),
) -> AdminAnalyticsResponse:
    """Return platform-wide analytics for the requested time period."""
    return await admin_service.get_analytics(period=period)


@protected_router.get(
    "/reports",
    summary="Lista paginada da fila de denúncias de clipes",
)
async def list_admin_reports(
    admin_service: AdminServiceDep,
    report_status: AdminReportStatusFilter = Query(default="pending", alias="status"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=50),
) -> PaginatedResponse[AdminReportItemResponse]:
    """List moderation reports filtered by status."""
    return await admin_service.list_reports(
        status_filter=report_status,
        page=page,
        page_size=page_size,
    )


@protected_router.patch(
    "/reports/{report_id}",
    summary="Julga uma denúncia pendente (descartar, ocultar ou excluir o clipe)",
)
async def review_admin_report(
    report_id: UUID,
    payload: AdminReportReviewRequest,
    admin_user: AdminUserDep,
    admin_service: AdminServiceDep,
) -> AdminReportItemResponse:
    """Apply a moderation decision to a pending report."""
    return await admin_service.review_report(report_id, payload, admin_user)


@protected_router.get(
    "/clips",
    summary="Lista paginada global de clipes com contagem de denúncias pendentes",
)
async def list_admin_clips(
    admin_service: AdminServiceDep,
    q: str | None = Query(default=None, max_length=120),
    privacy: ClipPrivacy | None = Query(default=None),
    clip_status: ClipStatus | None = Query(default=None, alias="status"),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=50),
) -> PaginatedResponse[AdminClipItemResponse]:
    """List all platform clips with optional search, privacy, and status filters."""
    return await admin_service.list_clips(
        q=q,
        privacy=privacy,
        clip_status=clip_status,
        page=page,
        page_size=page_size,
    )


@protected_router.patch(
    "/clips/{clip_id}/privacy",
    summary="Altera forçadamente a privacidade de um clipe pela moderação",
)
async def update_admin_clip_privacy(
    clip_id: UUID,
    payload: AdminClipPrivacyUpdateRequest,
    admin_service: AdminServiceDep,
) -> AdminClipItemResponse:
    """Forcefully update a clip's privacy setting."""
    return await admin_service.update_clip_privacy(clip_id, payload)


@protected_router.delete(
    "/clips/{clip_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Exclui definitivamente um clipe do banco e do Cloudflare R2",
)
async def delete_admin_clip(
    clip_id: UUID,
    admin_user: AdminUserDep,
    admin_service: AdminServiceDep,
) -> None:
    """Permanently delete a clip and remove its R2 media objects."""
    await admin_service.delete_clip(clip_id, admin_user)


@protected_router.get(
    "/users",
    summary="Lista paginada global de usuários com contagens de clipes e denúncias",
)
async def list_admin_users(
    admin_service: AdminServiceDep,
    q: str | None = Query(default=None, max_length=120),
    is_active: bool | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> PaginatedResponse[AdminUserItemResponse]:
    """List all platform users with optional search and active filter."""
    return await admin_service.list_users(
        q=q,
        is_active=is_active,
        page=page,
        page_size=page_size,
    )


@protected_router.get(
    "/users/{user_id}/metrics",
    summary="Retorna métricas agregadas de perfil e denúncias de um usuário sob demanda",
)
async def get_admin_user_metrics(
    user_id: UUID,
    admin_service: AdminServiceDep,
) -> AdminUserMetricsResponse:
    """Return SQL-aggregated clip, collection, and report KPIs for a user."""
    return await admin_service.get_user_metrics(user_id)


@protected_router.get(
    "/users/{user_id}/reports",
    summary="Lista paginada de denúncias feitas ou recebidas por um usuário",
)
async def list_admin_user_reports(
    user_id: UUID,
    admin_service: AdminServiceDep,
    direction: Annotated[AdminUserReportDirection, Query()],
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=50)] = 20,
    report_status: Annotated[ReportStatus | None, Query(alias="status")] = None,
) -> PaginatedResponse[AdminUserReportItemResponse]:
    """List paginated reports made by or received on clips owned by user_id."""
    return await admin_service.list_user_reports(
        user_id,
        direction=direction,
        status_filter=report_status,
        page=page,
        page_size=page_size,
    )


@protected_router.patch(
    "/users/{user_id}/status",
    summary="Suspende ou reativa a conta de um usuário (revogando refresh tokens ao suspender)",
)
async def update_admin_user_status(
    user_id: UUID,
    payload: AdminUserStatusUpdateRequest,
    admin_user: AdminUserDep,
    admin_service: AdminServiceDep,
) -> AdminUserItemResponse:
    """Suspend or reactivate a user account with admin protection guards."""
    return await admin_service.update_user_status(user_id, payload, admin_user)


router.include_router(protected_router)
