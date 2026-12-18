"""Business logic service for platform administration, analytics, and moderation."""

from datetime import UTC, date, datetime, timedelta
from typing import cast
from uuid import UUID

from fastapi import status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import UserScopedTTLCache, analytics_cache
from app.core.config import Settings, get_settings
from app.core.database import check_database_connection
from app.core.exceptions import AppError
from app.core.security import (
    ADMIN_STEP_UP_REQUIRED_CODE,
    ADMIN_STEP_UP_TTL_SECONDS,
    create_admin_step_up_token,
    decode_admin_step_up_token,
    decrypt_totp_secret,
    verify_totp_code,
)
from app.models.clip import Clip
from app.models.report import ClipReport
from app.models.user import User
from app.repositories.admin_repository import AdminRepository
from app.repositories.clip_repository import ClipRepository
from app.repositories.refresh_token_repository import RefreshTokenRepository
from app.repositories.report_repository import ReportRepository
from app.repositories.user_repository import UserRepository
from app.schemas.admin import (
    AdminAnalyticsResponse,
    AdminAnalyticsSummary,
    AdminClipItemResponse,
    AdminClipPrivacyUpdateRequest,
    AdminClipsOverview,
    AdminDailySeriesPoint,
    AdminModerationOverview,
    AdminOverviewResponse,
    AdminReportClipSummary,
    AdminReportItemResponse,
    AdminReportReviewRequest,
    AdminReportStatusFilter,
    AdminStepUpRequest,
    AdminStepUpResponse,
    AdminSystemOverview,
    AdminTopCreatorItem,
    AdminUserBrief,
    AdminUserItemResponse,
    AdminUserMetricsProfile,
    AdminUserMetricsResponse,
    AdminUserReportCounterpart,
    AdminUserReportDirection,
    AdminUserReportItemResponse,
    AdminUsersOverview,
    AdminUserStatusUpdateRequest,
)
from app.schemas.analytics import AnalyticsPeriod, GameAnalyticsItem
from app.schemas.clip import ClipGameSummary, ClipPrivacy, ClipStatus
from app.schemas.common import PaginatedResponse
from app.schemas.report import ReportReason, ReportStatus
from app.schemas.user import resolve_display_name, resolve_user_avatar_url
from app.services.analytics_metrics import resolve_period_window
from app.services.storage_service import StorageService

USER_NOT_FOUND_MESSAGE = "O usuário solicitado não foi encontrado."


def _build_admin_daily_series(
    users_by_day: dict[date, int],
    clips_by_day: dict[date, int],
    views_by_day: dict[date, int],
    *,
    start_date: date | None,
    end_date: date,
) -> list[AdminDailySeriesPoint]:
    """Build a gap-free daily time series combining new users, clips, and views."""
    effective_start = start_date
    if effective_start is None:
        all_dates = set(users_by_day) | set(clips_by_day) | set(views_by_day)
        if not all_dates:
            return []
        effective_start = min(all_dates)

    if effective_start > end_date:
        return []

    points: list[AdminDailySeriesPoint] = []
    cursor = effective_start
    while cursor <= end_date:
        points.append(
            AdminDailySeriesPoint(
                date=cursor.isoformat(),
                new_users=users_by_day.get(cursor, 0),
                new_clips=clips_by_day.get(cursor, 0),
                views=views_by_day.get(cursor, 0),
            )
        )
        cursor += timedelta(days=1)
    return points


class AdminService:
    """Orchestrates admin KPIs, platform analytics, report moderation, and user/clip actions."""

    def __init__(
        self,
        session: AsyncSession,
        storage_service: StorageService,
        *,
        public_base_url: str | None = None,
        cache: UserScopedTTLCache | None = None,
        settings: Settings | None = None,
    ) -> None:
        self._session = session
        self._storage = storage_service
        self._public_base_url = public_base_url
        self._cache = cache or analytics_cache
        self._settings = settings
        self._admin_repo = AdminRepository(session)
        self._report_repo = ReportRepository(session)
        self._clip_repo = ClipRepository(session)
        self._user_repo = UserRepository(session)
        self._refresh_token_repo = RefreshTokenRepository(session)

    def verify_step_up(
        self,
        admin_user: User,
        payload: AdminStepUpRequest,
        *,
        settings: Settings | None = None,
        now: datetime | None = None,
    ) -> AdminStepUpResponse:
        """Verify an admin user's TOTP code and issue a 30-second step-up JWT."""
        resolved_settings = settings or self._settings or get_settings()

        if not admin_user.is_2fa_enabled or not admin_user.totp_secret_encrypted:
            raise AppError(
                status_code=status.HTTP_403_FORBIDDEN,
                code="ADMIN_2FA_NOT_ENABLED",
                message="Ative o 2FA na sua conta antes de aceder ao painel administrativo.",
            )

        secret = decrypt_totp_secret(admin_user.totp_secret_encrypted, resolved_settings)
        if not verify_totp_code(secret, payload.code):
            raise AppError(
                status_code=status.HTTP_403_FORBIDDEN,
                code="INVALID_ADMIN_2FA_CODE",
                message="Código 2FA inválido ou expirado.",
            )

        token, expires_at = create_admin_step_up_token(
            admin_user.id,
            resolved_settings,
            now=now,
        )
        return AdminStepUpResponse(
            step_up_token=token,
            expires_in_seconds=ADMIN_STEP_UP_TTL_SECONDS,
            expires_at=expires_at,
        )

    def refresh_step_up(
        self,
        admin_user: User,
        raw_step_up_token: str | None,
        *,
        settings: Settings | None = None,
        now: datetime | None = None,
    ) -> AdminStepUpResponse:
        """Validate an active X-Admin-Step-Up JWT and issue a renewed 30-second token."""
        resolved_settings = settings or self._settings or get_settings()
        expired_message = "Sessão administrativa expirada."

        if not raw_step_up_token:
            raise AppError(
                status_code=status.HTTP_403_FORBIDDEN,
                code=ADMIN_STEP_UP_REQUIRED_CODE,
                message=expired_message,
            )

        decode_admin_step_up_token(
            raw_step_up_token,
            expected_user_id=admin_user.id,
            settings=resolved_settings,
            error_message=expired_message,
        )

        token, expires_at = create_admin_step_up_token(
            admin_user.id,
            resolved_settings,
            now=now,
        )
        return AdminStepUpResponse(
            step_up_token=token,
            expires_in_seconds=ADMIN_STEP_UP_TTL_SECONDS,
            expires_at=expires_at,
        )

    async def get_overview(self, *, now: datetime | None = None) -> AdminOverviewResponse:
        """Return live platform KPIs across users, clips, moderation queue, and system health."""
        now_utc = (now or datetime.now(UTC)).astimezone(UTC)
        since_24h = now_utc - timedelta(hours=24)

        users_stats = await self._admin_repo.get_users_overview(since_24h=since_24h)
        clips_stats = await self._admin_repo.get_clips_overview(since_24h=since_24h)
        pending_reports = await self._report_repo.count_pending_total()
        is_db_connected = await check_database_connection(self._session)

        return AdminOverviewResponse(
            users=AdminUsersOverview(
                total=users_stats.total,
                active=users_stats.active,
                suspended=users_stats.suspended,
                verified=users_stats.verified,
                with_2fa=users_stats.with_2fa,
                with_discord=users_stats.with_discord,
                new_last_24h=users_stats.new_last_24h,
            ),
            clips=AdminClipsOverview(
                total=clips_stats.total,
                ready=clips_stats.ready,
                pending_upload=clips_stats.pending_upload,
                failed=clips_stats.failed,
                new_last_24h=clips_stats.new_last_24h,
                total_storage_bytes=clips_stats.total_storage_bytes,
            ),
            moderation=AdminModerationOverview(pending_reports_count=pending_reports),
            system=AdminSystemOverview(
                api_status="ok" if is_db_connected else "degraded",
                database="connected" if is_db_connected else "disconnected",
            ),
        )

    async def get_analytics(
        self,
        *,
        period: AnalyticsPeriod = "30d",
        now: datetime | None = None,
    ) -> AdminAnalyticsResponse:
        """Return platform-wide summary metrics, daily series, games, and top creators."""
        since_utc, start_date, end_date = resolve_period_window(period, now=now)
        summary = await self._admin_repo.get_platform_summary(since=since_utc)
        users_by_day, clips_by_day, views_by_day = await self._admin_repo.get_daily_platform_counts(
            since=since_utc,
        )
        games = await self._admin_repo.get_game_analytics(since=since_utc)
        creators = await self._admin_repo.get_top_creators(since=since_utc, limit=10)

        return AdminAnalyticsResponse(
            period=period,
            summary=AdminAnalyticsSummary(
                new_users=summary.new_users,
                new_clips=summary.new_clips,
                total_views=summary.total_views,
                total_likes=summary.total_likes,
                total_favorites=summary.total_favorites,
                avg_retention_pct=summary.avg_retention_pct,
                completion_rate_pct=summary.completion_rate_pct,
            ),
            daily_series=_build_admin_daily_series(
                users_by_day,
                clips_by_day,
                views_by_day,
                start_date=start_date,
                end_date=end_date,
            ),
            by_game=[
                GameAnalyticsItem(
                    game_id=item.game_id,
                    game_name=item.game_name,
                    clips_count=item.clips_count,
                    total_views=item.total_views,
                    avg_retention_pct=item.avg_retention_pct,
                )
                for item in games
            ],
            top_creators=[
                AdminTopCreatorItem(
                    user_id=entry.user.id,
                    username=entry.user.username,
                    display_name=resolve_display_name(entry.user),
                    avatar_url=resolve_user_avatar_url(
                        entry.user,
                        public_base_url=self._public_base_url,
                    ),
                    clips_count=entry.clips_count,
                    total_views=entry.total_views,
                    total_likes=entry.total_likes,
                )
                for entry in creators
            ],
        )

    async def list_reports(
        self,
        *,
        status_filter: AdminReportStatusFilter = "pending",
        page: int = 1,
        page_size: int = 20,
    ) -> PaginatedResponse[AdminReportItemResponse]:
        """List paginated moderation reports filtered by status."""
        reports, total = await self._report_repo.list_reports(
            status_filter=status_filter,
            page=page,
            page_size=page_size,
        )
        return PaginatedResponse.create(
            items=[self._to_report_item(report) for report in reports],
            page=page,
            page_size=page_size,
            total=total,
        )

    async def review_report(
        self,
        report_id: UUID,
        payload: AdminReportReviewRequest,
        admin_user: User,
    ) -> AdminReportItemResponse:
        """Dismiss or resolve a pending report, optionally hiding or deleting the clip."""
        report = await self._report_repo.get_by_id(report_id)
        if report is None:
            raise AppError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="RESOURCE_NOT_FOUND",
                message="A denúncia solicitada não foi encontrada.",
            )
        if report.status != "pending":
            raise AppError(
                status_code=status.HTTP_400_BAD_REQUEST,
                code="BAD_REQUEST",
                message="Esta denúncia já foi analisada anteriormente.",
            )

        now = datetime.now(UTC)
        if payload.action == "dismiss":
            report.status = "dismissed"
            report.reviewed_by_id = admin_user.id
            report.reviewed_by = admin_user
            report.resolution_note = payload.resolution_note
            report.resolved_at = now
            await self._session.commit()
            return self._to_report_item(report)

        if payload.action == "resolve_hide_clip":
            return await self._resolve_hide_clip(report, payload.resolution_note, admin_user, now)

        return await self._resolve_delete_clip(report, payload.resolution_note, admin_user, now)

    async def list_clips(
        self,
        *,
        q: str | None = None,
        privacy: ClipPrivacy | None = None,
        clip_status: ClipStatus | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> PaginatedResponse[AdminClipItemResponse]:
        """List all clips globally with pending report counts batch-loaded."""
        clips, total = await self._admin_repo.list_clips(
            q=q,
            privacy=privacy,
            clip_status=clip_status,
            page=page,
            page_size=page_size,
        )
        pending_counts = await self._report_repo.count_pending_by_clip_ids(
            [clip.id for clip in clips]
        )
        return PaginatedResponse.create(
            items=[
                self._to_clip_item(clip, pending_reports_count=pending_counts.get(clip.id, 0))
                for clip in clips
            ],
            page=page,
            page_size=page_size,
            total=total,
        )

    async def update_clip_privacy(
        self,
        clip_id: UUID,
        payload: AdminClipPrivacyUpdateRequest,
    ) -> AdminClipItemResponse:
        """Forcefully update any clip's privacy as an administrator."""
        clip = await self._clip_repo.get_by_id(clip_id)
        if clip is None:
            raise AppError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="RESOURCE_NOT_FOUND",
                message="O clipe solicitado não foi encontrado.",
            )

        clip.privacy = payload.privacy
        await self._session.commit()
        self._cache.invalidate_user(clip.user_id)

        pending_counts = await self._report_repo.count_pending_by_clip_ids([clip.id])
        return self._to_clip_item(clip, pending_reports_count=pending_counts.get(clip.id, 0))

    async def delete_clip(self, clip_id: UUID, admin_user: User) -> None:
        """Permanently delete a clip from PostgreSQL and Cloudflare R2."""
        clip = await self._clip_repo.get_by_id(clip_id, load_relations=False)
        if clip is None:
            raise AppError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="RESOURCE_NOT_FOUND",
                message="O clipe solicitado não foi encontrado.",
            )

        now = datetime.now(UTC)
        object_keys = self._collect_clip_object_keys(clip)
        owner_id = clip.user_id

        await self._report_repo.resolve_pending_for_clip(
            clip.id,
            reviewed_by_id=admin_user.id,
            resolution_note="Clipe removido pela moderação.",
            resolved_at=now,
        )
        await self._clip_repo.delete(clip)
        await self._session.commit()
        await self._storage.delete_objects(object_keys)
        self._cache.invalidate_user(owner_id)

    async def list_users(
        self,
        *,
        q: str | None = None,
        is_active: bool | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> PaginatedResponse[AdminUserItemResponse]:
        """List platform users paginated with batch-loaded clip and report counts."""
        users, total = await self._admin_repo.list_users(
            q=q,
            is_active=is_active,
            page=page,
            page_size=page_size,
        )
        user_ids = [user.id for user in users]
        clips_counts = await self._admin_repo.count_clips_by_user_ids(user_ids)
        reports_counts = await self._report_repo.count_reports_against_user_ids(user_ids)
        return PaginatedResponse.create(
            items=[
                self._to_user_item(
                    user,
                    clips_count=clips_counts.get(user.id, 0),
                    reports_count=reports_counts.get(user.id, 0),
                )
                for user in users
            ],
            page=page,
            page_size=page_size,
            total=total,
        )

    async def get_user_metrics(self, user_id: UUID) -> AdminUserMetricsResponse:
        """Return on-demand SQL-aggregated profile and report KPIs for a single user."""
        target_user = await self._get_user_or_404(user_id)
        stats = await self._admin_repo.get_user_metrics(user_id)
        avg_views = (
            round(stats.total_views / stats.clips_count, 2) if stats.clips_count > 0 else 0.0
        )
        return AdminUserMetricsResponse(
            user=AdminUserMetricsProfile(
                id=target_user.id,
                username=target_user.username,
                display_name=resolve_display_name(target_user),
                avatar_url=resolve_user_avatar_url(
                    target_user,
                    public_base_url=self._public_base_url,
                ),
                is_admin=bool(target_user.is_admin),
                is_active=bool(target_user.is_active),
                created_at=target_user.created_at,
            ),
            clips_count=stats.clips_count,
            total_views=stats.total_views,
            avg_views_per_clip=avg_views,
            total_likes_received=stats.total_likes_received,
            total_favorites_received=stats.total_favorites_received,
            collections_count=stats.collections_count,
            storage_bytes=stats.storage_bytes,
            total_duration_seconds=stats.total_duration_seconds,
            last_clip_at=stats.last_clip_at,
            reports_made_count=stats.reports_made_count,
            reports_received_count=stats.reports_received_count,
            reports_received_pending_count=stats.reports_received_pending_count,
        )

    async def list_user_reports(
        self,
        user_id: UUID,
        *,
        direction: AdminUserReportDirection,
        status_filter: ReportStatus | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> PaginatedResponse[AdminUserReportItemResponse]:
        """List paginated reports made by or received on clips owned by user_id."""
        await self._get_user_or_404(user_id)
        reports, total = await self._report_repo.list_user_reports(
            user_id,
            direction=direction,
            status_filter=status_filter,
            page=page,
            page_size=page_size,
        )
        return PaginatedResponse.create(
            items=[self._to_user_report_item(report, direction=direction) for report in reports],
            page=page,
            page_size=page_size,
            total=total,
        )

    async def update_user_status(
        self,
        user_id: UUID,
        payload: AdminUserStatusUpdateRequest,
        admin_user: User,
    ) -> AdminUserItemResponse:
        """Suspend or reactivate a user account, revoking active sessions on suspension."""
        target_user = await self._get_user_or_404(user_id)

        if not payload.is_active:
            if target_user.id == admin_user.id:
                raise AppError(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    code="BAD_REQUEST",
                    message="Você não pode suspender a sua própria conta.",
                )
            if target_user.is_admin:
                raise AppError(
                    status_code=status.HTTP_403_FORBIDDEN,
                    code="FORBIDDEN",
                    message="Não é possível suspender outra conta de administrador.",
                )

        target_user.is_active = payload.is_active
        await self._user_repo.save(target_user)
        if not payload.is_active:
            await self._refresh_token_repo.revoke_all_for_user(
                target_user.id,
                revoked_at=datetime.now(UTC),
            )
        await self._session.commit()

        clips_counts = await self._admin_repo.count_clips_by_user_ids([target_user.id])
        reports_counts = await self._report_repo.count_reports_against_user_ids([target_user.id])
        return self._to_user_item(
            target_user,
            clips_count=clips_counts.get(target_user.id, 0),
            reports_count=reports_counts.get(target_user.id, 0),
        )

    async def _resolve_hide_clip(
        self,
        report: ClipReport,
        resolution_note: str | None,
        admin_user: User,
        now: datetime,
    ) -> AdminReportItemResponse:
        owner_id: UUID | None = None
        if report.clip is not None:
            report.clip.privacy = "unlisted"
            owner_id = report.clip.user_id

        await self._mark_report_and_siblings_resolved(report, resolution_note, admin_user, now)
        await self._session.commit()
        if owner_id is not None:
            self._cache.invalidate_user(owner_id)
        return self._to_report_item(report)

    async def _resolve_delete_clip(
        self,
        report: ClipReport,
        resolution_note: str | None,
        admin_user: User,
        now: datetime,
    ) -> AdminReportItemResponse:
        clip = report.clip
        object_keys = self._collect_clip_object_keys(clip) if clip is not None else []
        owner_id = clip.user_id if clip is not None else None

        await self._mark_report_and_siblings_resolved(report, resolution_note, admin_user, now)
        if clip is not None:
            await self._clip_repo.delete(clip)
            report.clip_id = None
            report.clip = None

        await self._session.commit()
        if object_keys:
            await self._storage.delete_objects(object_keys)
        if owner_id is not None:
            self._cache.invalidate_user(owner_id)
        return self._to_report_item(report)

    async def _mark_report_and_siblings_resolved(
        self,
        report: ClipReport,
        resolution_note: str | None,
        admin_user: User,
        now: datetime,
    ) -> None:
        if report.clip_id is not None:
            await self._report_repo.resolve_pending_for_clip(
                report.clip_id,
                reviewed_by_id=admin_user.id,
                resolution_note=resolution_note,
                resolved_at=now,
            )
        report.status = "resolved"
        report.reviewed_by_id = admin_user.id
        report.reviewed_by = admin_user
        report.resolution_note = resolution_note
        report.resolved_at = now

    @staticmethod
    def _collect_clip_object_keys(clip: Clip) -> list[str]:
        keys = [clip.video_object_key]
        if clip.thumbnail_object_key:
            keys.append(clip.thumbnail_object_key)
        return keys

    async def _get_user_or_404(self, user_id: UUID) -> User:
        target_user = await self._user_repo.get_by_id(user_id)
        if target_user is None:
            raise AppError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="RESOURCE_NOT_FOUND",
                message=USER_NOT_FOUND_MESSAGE,
            )
        return target_user

    def _to_user_report_item(
        self,
        report: ClipReport,
        *,
        direction: AdminUserReportDirection,
    ) -> AdminUserReportItemResponse:
        counterpart_user = (
            report.reporter
            if direction == "received"
            else (report.clip.author if report.clip is not None else None)
        )
        counterpart = (
            AdminUserReportCounterpart(
                id=counterpart_user.id,
                username=counterpart_user.username,
                avatar_url=resolve_user_avatar_url(
                    counterpart_user,
                    public_base_url=self._public_base_url,
                ),
            )
            if counterpart_user is not None
            else None
        )
        target_title = report.clip.title if report.clip is not None else report.clip_title_snapshot
        return AdminUserReportItemResponse(
            id=report.id,
            direction=direction,
            reason=cast(ReportReason, report.reason),
            description=report.description,
            status=cast(ReportStatus, report.status),
            target_type="clip",
            target_id=report.clip_id,
            target_title=target_title,
            counterpart=counterpart,
            created_at=report.created_at,
            resolved_at=report.resolved_at,
        )

    def _to_user_brief(self, user: User) -> AdminUserBrief:
        return AdminUserBrief(
            id=user.id,
            username=user.username,
            display_name=resolve_display_name(user),
            avatar_url=resolve_user_avatar_url(user, public_base_url=self._public_base_url),
        )

    def _to_report_item(self, report: ClipReport) -> AdminReportItemResponse:
        clip_summary: AdminReportClipSummary | None = None
        if report.clip is not None:
            clip_summary = AdminReportClipSummary(
                id=report.clip.id,
                slug=report.clip.slug,
                title=report.clip.title,
                video_url=self._storage.build_public_url(report.clip.video_object_key),
                thumbnail_url=(
                    self._storage.build_public_url(report.clip.thumbnail_object_key)
                    if report.clip.thumbnail_object_key
                    else None
                ),
                privacy=report.clip.privacy,  # type: ignore[arg-type]
                author=self._to_user_brief(report.clip.author),
            )

        return AdminReportItemResponse(
            id=report.id,
            clip_id=report.clip_id,
            clip_title_snapshot=report.clip_title_snapshot,
            clip_slug_snapshot=report.clip_slug_snapshot,
            reason=report.reason,  # type: ignore[arg-type]
            description=report.description,
            status=report.status,  # type: ignore[arg-type]
            resolution_note=report.resolution_note,
            resolved_at=report.resolved_at,
            created_at=report.created_at,
            updated_at=report.updated_at,
            clip=clip_summary,
            reporter=self._to_user_brief(report.reporter),
            reviewed_by=(
                self._to_user_brief(report.reviewed_by) if report.reviewed_by is not None else None
            ),
        )

    def _to_clip_item(
        self,
        clip: Clip,
        *,
        pending_reports_count: int,
    ) -> AdminClipItemResponse:
        return AdminClipItemResponse(
            id=clip.id,
            slug=clip.slug,
            title=clip.title,
            status=clip.status,  # type: ignore[arg-type]
            privacy=clip.privacy,  # type: ignore[arg-type]
            video_url=self._storage.build_public_url(clip.video_object_key),
            thumbnail_url=(
                self._storage.build_public_url(clip.thumbnail_object_key)
                if clip.thumbnail_object_key
                else None
            ),
            file_size_bytes=clip.file_size_bytes,
            duration_seconds=float(clip.duration_seconds),
            views_count=clip.views_count,
            likes_count=clip.likes_count,
            favorites_count=clip.favorites_count,
            pending_reports_count=pending_reports_count,
            author=self._to_user_brief(clip.author),
            game=ClipGameSummary.model_validate(clip.game) if clip.game is not None else None,
            created_at=clip.created_at,
            updated_at=clip.updated_at,
        )

    def _to_user_item(
        self,
        user: User,
        *,
        clips_count: int,
        reports_count: int,
    ) -> AdminUserItemResponse:
        discord_linked = bool(user.discord_id)
        return AdminUserItemResponse(
            id=user.id,
            username=user.username,
            email=user.email,
            display_name=resolve_display_name(user),
            avatar_url=resolve_user_avatar_url(user, public_base_url=self._public_base_url),
            is_active=bool(user.is_active),
            is_email_verified=bool(user.is_email_verified),
            is_2fa_enabled=bool(user.is_2fa_enabled),
            is_admin=bool(user.is_admin),
            discord_linked=discord_linked,
            discord_username=user.discord_username if discord_linked else None,
            clips_count=clips_count,
            reports_count=reports_count,
            created_at=user.created_at,
        )
