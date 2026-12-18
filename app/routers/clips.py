"""Clips upload, discovery, and CRUD HTTP router (/api/v1/clips)."""

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, BackgroundTasks, Depends, Query, Request, status
from fastapi.responses import StreamingResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.core.dependencies import (
    get_current_user,
    get_discord_webhook_service,
    get_optional_user,
    get_verified_user,
)
from app.core.rate_limit import (
    check_clip_telemetry_rate_limit,
    check_clip_view_rate_limit,
    check_user_rate_limit,
)
from app.models.user import User
from app.schemas.clip import (
    ClipDetailResponse,
    ClipFavoriteResponse,
    ClipLikeResponse,
    ClipListParams,
    ClipSummaryResponse,
    ClipUpdateRequest,
    ClipViewResponse,
    UploadUrlRequest,
    UploadUrlResponse,
)
from app.schemas.common import PaginatedResponse
from app.schemas.report import (
    ClipReportCreateRequest,
    ClipReportCreateResponse,
    ClipReportPublicResponse,
)
from app.schemas.telemetry import ClipTelemetryRequest, ClipTelemetryResponse
from app.schemas.timeline_reaction import (
    ClipTimelineReactionsListResponse,
    ClipTimelineReactionToggleRequest,
    ClipTimelineReactionToggleResponse,
)
from app.services.clip_service import ClipService
from app.services.clip_watermark_service import (
    ClipWatermarkService,
    WatermarkPosition,
    WatermarkVariant,
)
from app.services.discord_webhook_service import DiscordWebhookService
from app.services.report_service import ReportService
from app.services.storage_service import StorageService
from app.services.telemetry_service import TelemetryService
from app.services.timeline_reaction_service import TimelineReactionService

router = APIRouter(prefix="/clips", tags=["Clips"])


def get_storage_service(settings: Settings = Depends(get_settings)) -> StorageService:
    """Provide StorageService dependency."""
    return StorageService(settings=settings)


def get_clip_service(
    session: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
    storage_service: StorageService = Depends(get_storage_service),
    webhook_service: DiscordWebhookService = Depends(get_discord_webhook_service),
) -> ClipService:
    """Provide ClipService dependency."""
    return ClipService(
        session=session,
        settings=settings,
        storage_service=storage_service,
        webhook_service=webhook_service,
    )


def get_telemetry_service(
    session: AsyncSession = Depends(get_db),
) -> TelemetryService:
    """Provide TelemetryService dependency."""
    return TelemetryService(session=session)


def get_report_service(
    session: AsyncSession = Depends(get_db),
) -> ReportService:
    """Provide ReportService dependency."""
    return ReportService(session=session)


def get_timeline_reaction_service(
    session: Annotated[AsyncSession, Depends(get_db)],
) -> TimelineReactionService:
    """Provide TimelineReactionService dependency."""
    return TimelineReactionService(session=session)


def get_clip_watermark_service(
    session: Annotated[AsyncSession, Depends(get_db)],
    storage_service: Annotated[StorageService, Depends(get_storage_service)],
) -> ClipWatermarkService:
    """Provide ClipWatermarkService dependency."""
    return ClipWatermarkService(session=session, storage_service=storage_service)


CurrentUserDep = Annotated[User, Depends(get_current_user)]
OptionalUserDep = Annotated[User | None, Depends(get_optional_user)]
ReportServiceDep = Annotated[ReportService, Depends(get_report_service)]
TimelineReactionServiceDep = Annotated[
    TimelineReactionService,
    Depends(get_timeline_reaction_service),
]
ClipWatermarkServiceDep = Annotated[
    ClipWatermarkService,
    Depends(get_clip_watermark_service),
]


@router.post(
    "/upload-url",
    status_code=status.HTTP_201_CREATED,
    summary="Gera Presigned PUT URLs do Cloudflare R2 para upload direto",
)
async def request_upload_url(
    payload: UploadUrlRequest,
    current_user: User = Depends(get_verified_user),
    clip_service: ClipService = Depends(get_clip_service),
) -> UploadUrlResponse:
    """Validate clip metadata and issue presigned R2 upload URLs."""
    await check_user_rate_limit(
        scope="clips_upload_url",
        user_id=current_user.id,
        max_requests=10,
        window_seconds=3600,
    )
    return await clip_service.create_upload_url(payload, current_user)


@router.post(
    "/{clip_id}/confirm-upload",
    summary="Confirma upload direto no R2 via HeadObject e publica o clipe",
)
async def confirm_clip_upload(
    clip_id: UUID,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_verified_user),
    clip_service: ClipService = Depends(get_clip_service),
) -> ClipDetailResponse:
    """Confirm R2 object upload and transition clip status to ready."""
    return await clip_service.confirm_upload(
        clip_id,
        current_user,
        background_tasks=background_tasks,
    )


@router.post(
    "/{clip_id}/confirm",
    include_in_schema=False,
)
async def confirm_clip_upload_alias(
    clip_id: UUID,
    background_tasks: BackgroundTasks,
    current_user: User = Depends(get_verified_user),
    clip_service: ClipService = Depends(get_clip_service),
) -> ClipDetailResponse:
    """Alias route for POST /api/v1/clips/{clip_id}/confirm-upload."""
    return await clip_service.confirm_upload(
        clip_id,
        current_user,
        background_tasks=background_tasks,
    )


@router.post(
    "/{clip_id}/cancel-upload",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Cancela um envio pendente, remove o registro e exclui arquivos órfãos no R2",
)
async def cancel_clip_upload(
    clip_id: UUID,
    current_user: User = Depends(get_verified_user),
    clip_service: ClipService = Depends(get_clip_service),
) -> None:
    """Cancel an unconfirmed clip upload and remove DB record and R2 objects."""
    await clip_service.cancel_upload(clip_id, current_user)


@router.get(
    "",
    summary="Lista e busca clipes prontos respeitando privacidade",
)
async def list_clips(
    params: Annotated[ClipListParams, Query()],
    current_user: User | None = Depends(get_optional_user),
    clip_service: ClipService = Depends(get_clip_service),
) -> PaginatedResponse[ClipSummaryResponse]:
    """List ready clips with search, filtering, and pagination."""
    return await clip_service.list_clips(params, current_user=current_user)


@router.get(
    "/random",
    summary="Retorna um clipe público aleatório pronto para reprodução",
)
async def get_random_clip(
    game: str | None = Query(default=None, max_length=120),
    exclude_id: UUID | None = Query(default=None),
    current_user: User | None = Depends(get_optional_user),
    clip_service: ClipService = Depends(get_clip_service),
) -> ClipDetailResponse:
    """Return a randomly selected public ready clip."""
    return await clip_service.get_random_clip(
        game=game,
        exclude_id=exclude_id,
        current_user=current_user,
    )


@router.get(
    "/{clip_ref}",
    summary="Retorna detalhes completos do clipe por slug ou UUID",
)
async def get_clip_detail(
    clip_ref: str,
    current_user: User | None = Depends(get_optional_user),
    clip_service: ClipService = Depends(get_clip_service),
) -> ClipDetailResponse:
    """Get clip details by URL slug or UUID."""
    return await clip_service.get_clip_detail(clip_ref, current_user)


@router.patch(
    "/{clip_id}",
    summary="Atualiza metadados, jogo, tags ou privacidade do clipe",
)
async def update_clip(
    clip_id: UUID,
    payload: ClipUpdateRequest,
    current_user: User = Depends(get_current_user),
    clip_service: ClipService = Depends(get_clip_service),
) -> ClipDetailResponse:
    """Edit clip metadata (owner only)."""
    return await clip_service.update_clip(clip_id, payload, current_user)


@router.delete(
    "/{clip_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Exclui o clipe do banco e remove arquivos do Cloudflare R2",
)
async def delete_clip(
    clip_id: UUID,
    current_user: User = Depends(get_current_user),
    clip_service: ClipService = Depends(get_clip_service),
) -> None:
    """Delete clip and associated R2 media objects (owner only)."""
    await clip_service.delete_clip(clip_id, current_user)


@router.post(
    "/{clip_id}/like",
    summary="Curte o clipe de forma idempotente",
)
async def like_clip(
    clip_id: UUID,
    current_user: User = Depends(get_verified_user),
    clip_service: ClipService = Depends(get_clip_service),
) -> ClipLikeResponse:
    """Like a ready clip."""
    return await clip_service.like_clip(clip_id, current_user)


@router.delete(
    "/{clip_id}/like",
    summary="Remove a curtida do clipe de forma idempotente",
)
async def unlike_clip(
    clip_id: UUID,
    current_user: User = Depends(get_current_user),
    clip_service: ClipService = Depends(get_clip_service),
) -> ClipLikeResponse:
    """Remove like from a ready clip."""
    return await clip_service.unlike_clip(clip_id, current_user)


@router.post(
    "/{clip_id}/favorite",
    summary="Favorita o clipe de forma idempotente",
)
async def favorite_clip(
    clip_id: UUID,
    current_user: User = Depends(get_verified_user),
    clip_service: ClipService = Depends(get_clip_service),
) -> ClipFavoriteResponse:
    """Favorite a ready clip."""
    return await clip_service.favorite_clip(clip_id, current_user)


@router.delete(
    "/{clip_id}/favorite",
    summary="Remove o clipe dos favoritos de forma idempotente",
)
async def unfavorite_clip(
    clip_id: UUID,
    current_user: User = Depends(get_current_user),
    clip_service: ClipService = Depends(get_clip_service),
) -> ClipFavoriteResponse:
    """Remove clip from user favorites."""
    return await clip_service.unfavorite_clip(clip_id, current_user)


@router.post(
    "/{clip_id}/views",
    summary="Incrementa atomicamente o contador de visualizações do clipe",
)
async def register_clip_view(
    clip_id: UUID,
    request: Request,
    current_user: User | None = Depends(get_optional_user),
    clip_service: ClipService = Depends(get_clip_service),
) -> ClipViewResponse:
    """Increment clip view count with anti-F5 rate limit."""
    await check_clip_view_rate_limit(
        request=request,
        clip_id=clip_id,
        user_id=current_user.id if current_user else None,
    )
    return await clip_service.register_view(clip_id, current_user)


@router.post(
    "/{clip_id}/view",
    include_in_schema=False,
)
async def register_clip_view_alias(
    clip_id: UUID,
    request: Request,
    current_user: User | None = Depends(get_optional_user),
    clip_service: ClipService = Depends(get_clip_service),
) -> ClipViewResponse:
    """Alias route for POST /api/v1/clips/{clip_id}/views."""
    await check_clip_view_rate_limit(
        request=request,
        clip_id=clip_id,
        user_id=current_user.id if current_user else None,
    )
    return await clip_service.register_view(clip_id, current_user)


@router.post(
    "/{clip_id}/telemetry",
    summary="Registra ou atualiza telemetria de retenção de visualização do clipe",
)
async def record_clip_telemetry(
    clip_id: UUID,
    payload: ClipTelemetryRequest,
    request: Request,
    current_user: User | None = Depends(get_optional_user),
    telemetry_service: TelemetryService = Depends(get_telemetry_service),
) -> ClipTelemetryResponse:
    """Idempotently upsert a viewer watch session with retention checkpoints."""
    await check_clip_telemetry_rate_limit(
        request=request,
        clip_id=clip_id,
        user_id=current_user.id if current_user else None,
    )
    return await telemetry_service.record_telemetry(
        clip_id,
        payload,
        current_user=current_user,
    )


@router.post(
    "/{clip_id}/report",
    status_code=status.HTTP_201_CREATED,
    summary="Envia uma denúncia contra um clipe pronto para análise da moderação",
)
async def report_clip(
    clip_id: UUID,
    payload: ClipReportCreateRequest,
    current_user: User = Depends(get_verified_user),
    report_service: ReportService = Depends(get_report_service),
) -> ClipReportCreateResponse:
    """Create a pending moderation report for a ready clip (rate-limited per user)."""
    await check_user_rate_limit(
        scope="clips_report",
        user_id=current_user.id,
        max_requests=5,
        window_seconds=900,
    )
    return await report_service.create_clip_report(clip_id, payload, current_user)


@router.post(
    "/{clip_id}/reports",
    status_code=status.HTTP_201_CREATED,
    summary="Cria uma denúncia contra um clipe visível para análise da moderação",
)
async def create_clip_report(
    clip_id: UUID,
    payload: ClipReportCreateRequest,
    current_user: CurrentUserDep,
    report_service: ReportServiceDep,
) -> ClipReportPublicResponse:
    """Create a pending moderation report returning only safe public fields."""
    await check_user_rate_limit(
        scope="clips_report",
        user_id=current_user.id,
        max_requests=5,
        window_seconds=900,
    )
    return await report_service.create_clip_report_public(clip_id, payload, current_user)


@router.get(
    "/{clip_id}/timeline-reactions",
    summary="Lista reações rápidas agregadas por segundo na timeline do clipe",
)
async def list_clip_timeline_reactions(
    clip_id: UUID,
    current_user: OptionalUserDep,
    reaction_service: TimelineReactionServiceDep,
) -> ClipTimelineReactionsListResponse:
    """Return aggregated timeline emoji reactions for a ready accessible clip."""
    return await reaction_service.list_reactions(clip_id, current_user=current_user)


@router.post(
    "/{clip_id}/timeline-reactions",
    summary="Adiciona ou remove atomicamente uma reação na timeline do clipe",
)
async def toggle_clip_timeline_reaction(
    clip_id: UUID,
    payload: ClipTimelineReactionToggleRequest,
    current_user: CurrentUserDep,
    reaction_service: TimelineReactionServiceDep,
) -> ClipTimelineReactionToggleResponse:
    """Toggle an authenticated user's emoji reaction at a specific clip second."""
    return await reaction_service.toggle_reaction(
        clip_id,
        payload,
        current_user=current_user,
    )


@router.get(
    "/{clip_id}/download",
    summary="Baixa o clipe em MP4 com a marca d'água oficial da ClipAI gravada",
)
async def download_watermarked_clip(
    clip_id: UUID,
    current_user: OptionalUserDep,
    watermark_service: ClipWatermarkServiceDep,
    position: Annotated[WatermarkPosition, Query()] = "bottom-left",
    variant: Annotated[WatermarkVariant, Query()] = "full",
    include_username: Annotated[bool, Query()] = False,
) -> StreamingResponse:
    """Stream the FFmpeg-watermarked MP4 video as a downloadable attachment."""
    download = await watermark_service.prepare_download(
        clip_id,
        current_user=current_user,
        position=position,
        variant=variant,
        include_username=include_username,
    )
    headers = {
        "Content-Disposition": f'attachment; filename="{download.filename}"',
        "Cache-Control": "private, no-cache",
        "ETag": download.etag,
    }
    if download.content_length is not None:
        headers["Content-Length"] = str(download.content_length)
    return StreamingResponse(
        download.stream,
        media_type=download.content_type,
        headers=headers,
    )
