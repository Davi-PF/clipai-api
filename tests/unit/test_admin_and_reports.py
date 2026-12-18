"""Unit tests for RBAC admin guard, ClipReport, ReportService, AdminRepository, and AdminService."""

from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pyotp
import pytest
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.cache import UserScopedTTLCache
from app.core.config import Settings
from app.core.dependencies import get_admin_user, require_admin_step_up
from app.core.exceptions import AppError
from app.core.security import (
    ADMIN_STEP_UP_TTL_SECONDS,
    create_admin_step_up_token,
    decode_admin_step_up_token,
    encrypt_totp_secret,
    generate_totp_secret,
)
from app.models.clip import Clip
from app.models.game import Game
from app.models.report import ClipReport
from app.models.user import User
from app.repositories.admin_repository import (
    AdminRepository,
    ClipsOverviewStats,
    PlatformGameStat,
    PlatformSummaryStats,
    TopCreatorStat,
    UserMetricsStats,
    UsersOverviewStats,
    _escape_like_term,
)
from app.repositories.report_repository import ReportRepository
from app.schemas.admin import (
    AdminClipPrivacyUpdateRequest,
    AdminReportReviewRequest,
    AdminStepUpRequest,
    AdminStepUpResponse,
    AdminUserStatusUpdateRequest,
)
from app.schemas.report import ClipReportCreateRequest
from app.schemas.user import UserAuthSummary, UserMeResponse, UserUpdateRequest
from app.services.admin_service import AdminService, _build_admin_daily_series
from app.services.report_service import ReportService
from app.services.storage_service import StorageService


def _make_user(
    username: str = "fallen_br",
    *,
    is_admin: bool = False,
    is_active: bool = True,
    is_email_verified: bool = True,
) -> User:
    now = datetime.now(UTC)
    return User(
        id=uuid4(),
        username=username,
        email=f"{username}@clipai.com.br",
        password_hash="hashed",
        display_name=username,
        is_email_verified=is_email_verified,
        is_active=is_active,
        is_admin=is_admin,
        is_2fa_enabled=False,
        created_at=now,
        updated_at=now,
    )


def _make_clip(
    owner: User,
    *,
    status: str = "ready",
    privacy: str = "public",
    with_thumb: bool = True,
) -> Clip:
    now = datetime.now(UTC)
    clip_id = uuid4()
    return Clip(
        id=clip_id,
        slug=f"slug-{clip_id.hex[:8]}",
        user_id=owner.id,
        game_id=None,
        title="Clutch 1v4 na Mirage",
        description=None,
        status=status,
        privacy=privacy,
        video_object_key=f"clips/{owner.id}/{clip_id}/video.mp4",
        thumbnail_object_key=f"clips/{owner.id}/{clip_id}/thumb.webp" if with_thumb else None,
        file_size_bytes=5_000_000,
        duration_seconds=Decimal("30.00"),
        mime_type="video/mp4",
        technical_metadata={},
        views_count=120,
        likes_count=15,
        favorites_count=4,
        author=owner,
        game=Game(id=uuid4(), name="CS2", slug="cs2"),
        tags=[],
        created_at=now,
        updated_at=now,
    )


def _make_report(
    clip: Clip | None,
    reporter: User,
    *,
    status: str = "pending",
    reviewed_by: User | None = None,
) -> ClipReport:
    now = datetime.now(UTC)
    return ClipReport(
        id=uuid4(),
        clip_id=clip.id if clip is not None else None,
        reporter_id=reporter.id,
        reviewed_by_id=reviewed_by.id if reviewed_by is not None else None,
        clip_title_snapshot=clip.title if clip is not None else "Clipe removido",
        clip_slug_snapshot=clip.slug if clip is not None else "deleted-slug",
        reason="inappropriate_content",
        description="Conteúdo impróprio",
        status=status,
        resolution_note=None,
        resolved_at=None,
        clip=clip,
        reporter=reporter,
        reviewed_by=reviewed_by,
        created_at=now,
        updated_at=now,
    )


def test_get_admin_user_guard_and_user_schemas_expose_is_admin() -> None:
    """Verify get_admin_user blocks non-admins with 403 and schemas expose is_admin safely."""
    admin = _make_user("admin_user", is_admin=True)
    regular = _make_user("regular_user", is_admin=False)

    assert get_admin_user(admin) is admin
    with pytest.raises(AppError) as exc_info:
        get_admin_user(regular)
    assert exc_info.value.status_code == 403
    assert exc_info.value.code == "FORBIDDEN"
    assert exc_info.value.message == "Acesso restrito a administradores."

    assert UserAuthSummary.model_validate(admin).is_admin is True
    assert UserAuthSummary.model_validate(regular).is_admin is False
    assert UserMeResponse.model_validate(admin).is_admin is True
    assert UserMeResponse.model_validate(regular).is_admin is False

    # UserUpdateRequest never exposes or stores is_admin
    upd = UserUpdateRequest.model_validate({"display_name": "Test", "is_admin": True})
    assert "is_admin" not in upd.model_fields_set
    assert not hasattr(upd, "is_admin")


def test_report_and_admin_review_schemas_validation() -> None:
    """Validate report reason/action literals and whitespace normalization."""
    req = ClipReportCreateRequest(reason="spam", description="   ")
    assert req.description is None
    req_full = ClipReportCreateRequest(reason="copyright", description="  Clipe copiado  ")
    assert req_full.description == "Clipe copiado"

    with pytest.raises(ValidationError):
        ClipReportCreateRequest(reason="invalid_reason")  # type: ignore[arg-type]

    review = AdminReportReviewRequest(action="dismiss", resolution_note="  ")
    assert review.resolution_note is None
    review_with_note = AdminReportReviewRequest(
        action="resolve_hide_clip",
        resolution_note="  Ocultado por violação  ",
    )
    assert review_with_note.resolution_note == "Ocultado por violação"

    with pytest.raises(ValidationError):
        AdminReportReviewRequest(action="unknown")  # type: ignore[arg-type]


async def test_report_repository_queries() -> None:
    """Verify ReportRepository query methods, batch counts, and zero-total short-circuit."""
    session = AsyncMock(spec=AsyncSession)
    session.add = MagicMock()
    repo = ReportRepository(session)
    owner = _make_user("owner")
    reporter = _make_user("reporter")
    admin = _make_user("admin", is_admin=True)
    clip = _make_clip(owner)
    report = _make_report(clip, reporter)

    # has_pending_report True / False
    found_res = MagicMock()
    found_res.scalar_one_or_none.return_value = report.id
    empty_res = MagicMock()
    empty_res.scalar_one_or_none.return_value = None
    session.execute.side_effect = [found_res, empty_res]
    assert await repo.has_pending_report(reporter_id=reporter.id, clip_id=clip.id) is True
    assert await repo.has_pending_report(reporter_id=reporter.id, clip_id=clip.id) is False

    # create & get_by_id
    created = await repo.create(
        clip_id=clip.id,
        reporter_id=reporter.id,
        clip_title_snapshot=clip.title,
        clip_slug_snapshot=clip.slug,
        reason="spam",
        description="Spam",
    )
    assert created.status == "pending"
    session.add.assert_called_once_with(created)
    session.flush.assert_awaited()

    get_res = MagicMock()
    get_res.scalar_one_or_none.return_value = report
    session.execute.side_effect = [get_res]
    assert await repo.get_by_id(report.id) is report

    # list_reports: zero total short-circuits; non-zero with status='all' fetches items
    zero_count = MagicMock()
    zero_count.scalar_one.return_value = 0
    one_count = MagicMock()
    one_count.scalar_one.return_value = 1
    items_res = MagicMock()
    items_res.scalars.return_value.all.return_value = [report]
    session.execute.side_effect = [zero_count, one_count, items_res]
    assert await repo.list_reports(status_filter="pending") == ([], 0)
    listed, total = await repo.list_reports(status_filter="all", page=1, page_size=10)
    assert total == 1
    assert listed == [report]

    # resolve_pending_for_clip, count_pending_total, batch counts
    resolved_res = MagicMock()
    resolved_res.all.return_value = [(report.id,)]
    pending_total_res = MagicMock()
    pending_total_res.scalar_one.return_value = 3
    by_clip_res = MagicMock()
    by_clip_res.all.return_value = [(clip.id, 2), (None, 1)]
    by_user_res = MagicMock()
    by_user_res.all.return_value = [(owner.id, 4)]
    session.execute.side_effect = [resolved_res, pending_total_res, by_clip_res, by_user_res]

    updated_cnt = await repo.resolve_pending_for_clip(
        clip.id,
        reviewed_by_id=admin.id,
        resolution_note="Resolvido",
        resolved_at=datetime.now(UTC),
    )
    assert updated_cnt == 1
    assert await repo.count_pending_total() == 3
    assert await repo.count_pending_by_clip_ids([]) == {}
    assert await repo.count_pending_by_clip_ids([clip.id]) == {clip.id: 2}
    assert await repo.count_reports_against_user_ids([]) == {}
    assert await repo.count_reports_against_user_ids([owner.id]) == {owner.id: 4}
    session.commit.assert_not_awaited()


async def test_admin_repository_overview_analytics_and_listings() -> None:
    """Verify AdminRepository single-query aggregates, analytics, and pagination listings."""
    session = AsyncMock(spec=AsyncSession)
    repo = AdminRepository(session)
    now = datetime(2026, 12, 3, 15, 0, tzinfo=UTC)
    owner = _make_user("owner")
    clip = _make_clip(owner)

    # 1. Overview KPIs
    users_row = MagicMock()
    users_row.one.return_value = (10, 8, 2, 7, 3, 4, 1)
    clips_row = MagicMock()
    clips_row.one.return_value = (20, 18, 1, 1, 5, 100_000)
    session.execute.side_effect = [users_row, clips_row]

    u_stats = await repo.get_users_overview(since_24h=now)
    c_stats = await repo.get_clips_overview(since_24h=now)
    assert u_stats == UsersOverviewStats(10, 8, 2, 7, 3, 4, 1)
    assert c_stats == ClipsOverviewStats(20, 18, 1, 1, 5, 100_000)

    # 2. Platform summary (since=None -> all-time, 0 sessions; since!=None -> windowed + sessions)
    scalar = lambda v: MagicMock(scalar_one=MagicMock(return_value=v))  # noqa: E731
    eng_all_row = MagicMock(one=MagicMock(return_value=(500, 40, 10)))
    ret_zero_row = MagicMock(one=MagicMock(return_value=(0, 0, 0)))
    session.execute.side_effect = [scalar(5), scalar(12), eng_all_row, ret_zero_row]
    all_summary = await repo.get_platform_summary(since=None)
    assert all_summary == PlatformSummaryStats(5, 12, 500, 40, 10, 0.0, 0.0)

    ret_active_row = MagicMock(one=MagicMock(return_value=(4, 300, 3)))
    session.execute.side_effect = [
        scalar(2),
        scalar(3),
        scalar(50),
        scalar(10),
        scalar(4),
        ret_active_row,
    ]
    win_summary = await repo.get_platform_summary(since=now)
    assert win_summary == PlatformSummaryStats(2, 3, 50, 10, 4, 75.0, 75.0)

    # 3. Daily counts, game analytics, top creators
    day_u = MagicMock(all=MagicMock(return_value=[(date(2026, 12, 2), 2)]))
    day_c = MagicMock(all=MagicMock(return_value=[(datetime(2026, 12, 3, 0, 0, tzinfo=UTC), 3)]))
    day_v = MagicMock(all=MagicMock(return_value=[(date(2026, 12, 3), 25)]))
    game_rows = MagicMock(
        all=MagicMock(
            return_value=[
                (uuid4(), "CS2", 5, 200, 4, 300),
                (None, None, 2, 10, 0, 0),
            ]
        )
    )
    creator_rows = MagicMock(all=MagicMock(return_value=[(owner, 5, 200, 30)]))
    session.execute.side_effect = [day_u, day_c, day_v, game_rows, creator_rows]

    u_days, c_days, v_days = await repo.get_daily_platform_counts(since=now)
    assert u_days == {date(2026, 12, 2): 2}
    assert c_days == {date(2026, 12, 3): 3}
    assert v_days == {date(2026, 12, 3): 25}

    games = await repo.get_game_analytics(since=now)
    assert [g.game_name for g in games] == ["CS2", "Sem jogo"]
    assert games[0].avg_retention_pct == 75.0
    assert games[1].avg_retention_pct == 0.0

    creators = await repo.get_top_creators(since=now, limit=10)
    assert len(creators) == 1
    assert creators[0].user is owner
    assert creators[0].total_views == 200

    # 4. list_clips & list_users (empty short-circuit + filtered results + count_clips_by_user_ids)
    clip_items_res = MagicMock()
    clip_items_res.scalars.return_value.all.return_value = [clip]
    user_items_res = MagicMock()
    user_items_res.scalars.return_value.all.return_value = [owner]
    counts_res = MagicMock(all=MagicMock(return_value=[(owner.id, 3)]))
    session.execute.side_effect = [
        scalar(0),
        scalar(1),
        clip_items_res,
        scalar(0),
        scalar(1),
        user_items_res,
        counts_res,
    ]
    assert await repo.list_clips() == ([], 0)
    clips_page, clips_total = await repo.list_clips(
        q="clutch", privacy="public", clip_status="ready"
    )
    assert clips_total == 1
    assert clips_page == [clip]
    assert await repo.list_users() == ([], 0)
    users_page, users_total = await repo.list_users(q="owner", is_active=True)
    assert users_total == 1
    assert users_page == [owner]
    assert await repo.count_clips_by_user_ids([]) == {}
    assert await repo.count_clips_by_user_ids([owner.id]) == {owner.id: 3}
    session.commit.assert_not_awaited()


async def test_report_service_guards_and_creation() -> None:
    """Enforce ready status, self-report guard, duplicate 409, IntegrityError, and happy path."""
    session = AsyncMock(spec=AsyncSession)
    service = ReportService(session)
    service._clip_repo = AsyncMock()
    service._report_repo = AsyncMock()

    owner = _make_user("owner")
    reporter = _make_user("reporter")
    clip = _make_clip(owner)
    payload = ClipReportCreateRequest(reason="harassment", description="Ofensa no chat")

    # Missing or non-ready clip -> 404
    service._clip_repo.get_by_id.return_value = None
    with pytest.raises(AppError) as missing:
        await service.create_clip_report(clip.id, payload, reporter)
    assert missing.value.status_code == 404

    service._clip_repo.get_by_id.return_value = _make_clip(owner, status="pending_upload")
    with pytest.raises(AppError) as pending:
        await service.create_clip_report(clip.id, payload, reporter)
    assert pending.value.status_code == 404

    # Self-report -> 400
    service._clip_repo.get_by_id.return_value = clip
    with pytest.raises(AppError) as self_rep:
        await service.create_clip_report(clip.id, payload, owner)
    assert self_rep.value.status_code == 400

    # Duplicate pending -> 409
    service._report_repo.has_pending_report.return_value = True
    with pytest.raises(AppError) as dup:
        await service.create_clip_report(clip.id, payload, reporter)
    assert dup.value.status_code == 409

    # Race condition IntegrityError -> rollback + 409
    service._report_repo.has_pending_report.return_value = False
    service._report_repo.create.side_effect = IntegrityError("stmt", {}, Exception("dup"))
    with pytest.raises(AppError) as race:
        await service.create_clip_report(clip.id, payload, reporter)
    assert race.value.status_code == 409
    session.rollback.assert_awaited_once()

    # Happy path -> 201 payload with snapshots
    created = _make_report(clip, reporter)
    service._report_repo.create.side_effect = None
    service._report_repo.create.return_value = created
    resp = await service.create_clip_report(clip.id, payload, reporter)
    assert resp.id == created.id
    assert resp.clip_title_snapshot == clip.title
    assert resp.clip_slug_snapshot == clip.slug
    assert resp.status == "pending"
    session.commit.assert_awaited_once()


async def test_admin_service_overview_analytics_reports_clips_and_users(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify AdminService business logic, R2 cleanup, cache invalidation, and user guards."""
    session = AsyncMock(spec=AsyncSession)
    storage = MagicMock(spec=StorageService)
    storage.build_public_url.side_effect = lambda key: f"https://cdn.clipai.test/{key}"
    storage.delete_objects = AsyncMock()
    cache = UserScopedTTLCache(default_ttl_seconds=30.0)

    service = AdminService(
        session=session,
        storage_service=storage,
        public_base_url="https://cdn.clipai.test",
        cache=cache,
    )
    service._admin_repo = AsyncMock()
    service._report_repo = AsyncMock()
    service._clip_repo = AsyncMock()
    service._user_repo = AsyncMock()
    service._refresh_token_repo = AsyncMock()

    admin = _make_user("admin", is_admin=True)
    other_admin = _make_user("admin2", is_admin=True)
    creator = _make_user("creator")
    reporter = _make_user("reporter")
    clip = _make_clip(creator)

    # 1. Daily series edge cases
    assert _build_admin_daily_series({}, {}, {}, start_date=None, end_date=date(2026, 12, 3)) == []
    assert (
        _build_admin_daily_series(
            {},
            {},
            {},
            start_date=date(2026, 12, 5),
            end_date=date(2026, 12, 3),
        )
        == []
    )

    # 2. Overview (degraded DB branch)
    monkeypatch.setattr(
        "app.services.admin_service.check_database_connection",
        AsyncMock(return_value=False),
    )
    service._admin_repo.get_users_overview.return_value = UsersOverviewStats(5, 4, 1, 3, 1, 2, 1)
    service._admin_repo.get_clips_overview.return_value = ClipsOverviewStats(10, 8, 1, 1, 2, 40_000)
    service._report_repo.count_pending_total.return_value = 3
    overview = await service.get_overview(now=datetime(2026, 12, 3, 12, 0, tzinfo=UTC))
    assert overview.system.api_status == "degraded"
    assert overview.system.database == "disconnected"
    assert overview.moderation.pending_reports_count == 3

    # 3. Analytics
    service._admin_repo.get_platform_summary.return_value = PlatformSummaryStats(
        2, 4, 100, 20, 5, 72.5, 50.0
    )
    service._admin_repo.get_daily_platform_counts.return_value = (
        {date(2026, 12, 2): 1},
        {date(2026, 12, 3): 2},
        {date(2026, 12, 3): 40},
    )
    service._admin_repo.get_game_analytics.return_value = [
        PlatformGameStat(None, "Sem jogo", 4, 100, 72.5)
    ]
    service._admin_repo.get_top_creators.return_value = [TopCreatorStat(creator, 4, 100, 20)]
    analytics = await service.get_analytics(
        period="all",
        now=datetime(2026, 12, 3, 12, 0, tzinfo=UTC),
    )
    assert len(analytics.daily_series) == 2
    assert analytics.daily_series[0].date == "2026-12-02"
    assert analytics.top_creators[0].username == "creator"

    # 4. Review report: missing -> 404, already reviewed -> 400, dismiss, hide, delete
    service._report_repo.get_by_id.return_value = None
    with pytest.raises(AppError) as missing_rep:
        await service.review_report(uuid4(), AdminReportReviewRequest(action="dismiss"), admin)
    assert missing_rep.value.status_code == 404

    already_done = _make_report(clip, reporter, status="resolved", reviewed_by=admin)
    service._report_repo.get_by_id.return_value = already_done
    with pytest.raises(AppError) as done_rep:
        await service.review_report(
            already_done.id,
            AdminReportReviewRequest(action="dismiss"),
            admin,
        )
    assert done_rep.value.status_code == 400

    # Dismiss
    pending_rep = _make_report(clip, reporter, status="pending")
    service._report_repo.get_by_id.return_value = pending_rep
    dismissed = await service.review_report(
        pending_rep.id,
        AdminReportReviewRequest(action="dismiss", resolution_note="Falso positivo"),
        admin,
    )
    assert dismissed.status == "dismissed"
    assert dismissed.reviewed_by is not None
    assert dismissed.reviewed_by.id == admin.id

    # Resolve hide clip + cache invalidation
    cache.set(creator.id, "analytics:overview", {"cached": True})
    hide_rep = _make_report(clip, reporter, status="pending")
    service._report_repo.get_by_id.return_value = hide_rep
    hidden = await service.review_report(
        hide_rep.id,
        AdminReportReviewRequest(action="resolve_hide_clip", resolution_note="Ocultado"),
        admin,
    )
    assert hidden.status == "resolved"
    assert clip.privacy == "unlisted"
    assert cache.get(creator.id, "analytics:overview") is None

    # Resolve delete clip -> deletes from DB + R2 + invalidates cache
    cache.set(creator.id, "analytics:overview", {"cached": True})
    del_rep = _make_report(clip, reporter, status="pending")
    service._report_repo.get_by_id.return_value = del_rep
    deleted_resp = await service.review_report(
        del_rep.id,
        AdminReportReviewRequest(action="resolve_delete_clip", resolution_note="Removido"),
        admin,
    )
    assert deleted_resp.status == "resolved"
    assert deleted_resp.clip is None
    assert deleted_resp.clip_title_snapshot == clip.title
    service._clip_repo.delete.assert_awaited_once_with(clip)
    storage.delete_objects.assert_awaited_once_with(
        [clip.video_object_key, clip.thumbnail_object_key]
    )
    assert cache.get(creator.id, "analytics:overview") is None

    # 5. Clip privacy & delete 404 guards
    service._clip_repo.get_by_id.return_value = None
    with pytest.raises(AppError) as missing_clip_priv:
        await service.update_clip_privacy(
            uuid4(),
            AdminClipPrivacyUpdateRequest(privacy="unlisted"),
        )
    assert missing_clip_priv.value.status_code == 404

    with pytest.raises(AppError) as missing_clip_del:
        await service.delete_clip(uuid4(), admin)
    assert missing_clip_del.value.status_code == 404

    # 6. User status guards: 404, self-suspend 400, other-admin 403, suspend revokes tokens
    service._user_repo.get_by_id.return_value = None
    with pytest.raises(AppError) as missing_user:
        await service.update_user_status(
            uuid4(),
            AdminUserStatusUpdateRequest(is_active=False),
            admin,
        )
    assert missing_user.value.status_code == 404

    service._user_repo.get_by_id.return_value = admin
    with pytest.raises(AppError) as self_susp:
        await service.update_user_status(
            admin.id,
            AdminUserStatusUpdateRequest(is_active=False),
            admin,
        )
    assert self_susp.value.status_code == 400

    service._user_repo.get_by_id.return_value = other_admin
    with pytest.raises(AppError) as admin_susp:
        await service.update_user_status(
            other_admin.id,
            AdminUserStatusUpdateRequest(is_active=False),
            admin,
        )
    assert admin_susp.value.status_code == 403

    service._user_repo.get_by_id.return_value = creator
    service._admin_repo.count_clips_by_user_ids.return_value = {creator.id: 1}
    service._report_repo.count_reports_against_user_ids.return_value = {creator.id: 2}
    suspended = await service.update_user_status(
        creator.id,
        AdminUserStatusUpdateRequest(is_active=False),
        admin,
    )
    assert suspended.is_active is False
    assert suspended.clips_count == 1
    assert suspended.reports_count == 2
    service._refresh_token_repo.revoke_all_for_user.assert_awaited_once()


def test_admin_step_up_schema_dependency_and_service_unit(test_settings: Settings) -> None:
    """Verify step-up Pydantic validation, require_admin_step_up guard, and AdminService methods."""
    # Schema accepts 6-digit string (with whitespace trimming) and rejects invalid formats
    valid_req = AdminStepUpRequest(code=" 123456 ")
    assert valid_req.code == "123456"

    for invalid_code in ("12345", "1234567", "12ab56", "", 123456):
        with pytest.raises(ValidationError):
            AdminStepUpRequest.model_validate({"code": invalid_code})

    now = datetime.now(UTC)
    sample_resp = AdminStepUpResponse(
        step_up_token="tok",
        expires_in_seconds=ADMIN_STEP_UP_TTL_SECONDS,
        expires_at=now,
    )
    dumped = sample_resp.model_dump(by_alias=True)
    assert set(dumped.keys()) == {"stepUpToken", "expiresInSeconds", "expiresAt"}
    assert dumped["expiresInSeconds"] == 30

    # Setup AdminService and admin users
    session = AsyncMock(spec=AsyncSession)
    storage = MagicMock(spec=StorageService)
    service = AdminService(session=session, storage_service=storage, settings=test_settings)

    secret = generate_totp_secret()
    admin_with_2fa = _make_user("admin_2fa", is_admin=True)
    admin_with_2fa.is_2fa_enabled = True
    admin_with_2fa.totp_secret_encrypted = encrypt_totp_secret(secret, test_settings)

    admin_without_2fa = _make_user("admin_no_2fa", is_admin=True)
    admin_without_2fa.is_2fa_enabled = False
    admin_without_2fa.totp_secret_encrypted = None

    # Admin without 2FA -> 403 ADMIN_2FA_NOT_ENABLED
    no_2fa_payload = AdminStepUpRequest(code="123456")
    with pytest.raises(AppError) as no_2fa_exc:
        service.verify_step_up(admin_without_2fa, no_2fa_payload)
    assert no_2fa_exc.value.status_code == 403
    assert no_2fa_exc.value.code == "ADMIN_2FA_NOT_ENABLED"
    assert (
        no_2fa_exc.value.message
        == "Ative o 2FA na sua conta antes de aceder ao painel administrativo."
    )

    # Invalid TOTP code -> 403 INVALID_ADMIN_2FA_CODE
    valid_totp = pyotp.TOTP(secret).now()
    wrong_totp = "000000" if valid_totp != "000000" else "999999"
    wrong_code_payload = AdminStepUpRequest(code=wrong_totp)
    with pytest.raises(AppError) as wrong_code_exc:
        service.verify_step_up(admin_with_2fa, wrong_code_payload)
    assert wrong_code_exc.value.status_code == 403
    assert wrong_code_exc.value.code == "INVALID_ADMIN_2FA_CODE"
    assert wrong_code_exc.value.message == "Código 2FA inválido ou expirado."

    # Valid TOTP code -> issues 30s JWT
    issued = service.verify_step_up(admin_with_2fa, AdminStepUpRequest(code=valid_totp))
    assert issued.expires_in_seconds == 30
    decoded = decode_admin_step_up_token(
        issued.step_up_token,
        expected_user_id=admin_with_2fa.id,
        settings=test_settings,
    )
    assert decoded["purpose"] == "admin_step_up"
    assert decoded["sub"] == str(admin_with_2fa.id)

    # require_admin_step_up dependency accepts valid token and rejects missing/expired/wrong-sub
    assert (
        require_admin_step_up(
            admin_user=admin_with_2fa,
            settings=test_settings,
            x_admin_step_up=issued.step_up_token,
        )
        is admin_with_2fa
    )
    with pytest.raises(AppError) as missing_header_exc:
        require_admin_step_up(
            admin_user=admin_with_2fa,
            settings=test_settings,
            x_admin_step_up=None,
        )
    assert missing_header_exc.value.status_code == 403
    assert missing_header_exc.value.code == "ADMIN_STEP_UP_REQUIRED"
    assert (
        missing_header_exc.value.message
        == "Verificação 2FA obrigatória ou sessão administrativa expirada."
    )

    with pytest.raises(AppError) as wrong_owner_exc:
        require_admin_step_up(
            admin_user=admin_without_2fa,
            settings=test_settings,
            x_admin_step_up=issued.step_up_token,
        )
    assert wrong_owner_exc.value.status_code == 403
    assert wrong_owner_exc.value.code == "ADMIN_STEP_UP_REQUIRED"

    # refresh_step_up succeeds with valid token and rejects missing/expired tokens
    refreshed = service.refresh_step_up(admin_with_2fa, issued.step_up_token)
    assert refreshed.expires_in_seconds == 30
    assert refreshed.step_up_token != issued.step_up_token

    with pytest.raises(AppError) as missing_refresh_exc:
        service.refresh_step_up(admin_with_2fa, None)
    assert missing_refresh_exc.value.status_code == 403
    assert missing_refresh_exc.value.code == "ADMIN_STEP_UP_REQUIRED"
    assert missing_refresh_exc.value.message == "Sessão administrativa expirada."

    expired_token, _ = create_admin_step_up_token(
        admin_with_2fa.id,
        test_settings,
        now=now - timedelta(seconds=31),
    )
    with pytest.raises(AppError) as expired_refresh_exc:
        service.refresh_step_up(admin_with_2fa, expired_token)
    assert expired_refresh_exc.value.status_code == 403
    assert expired_refresh_exc.value.code == "ADMIN_STEP_UP_REQUIRED"
    assert expired_refresh_exc.value.message == "Sessão administrativa expirada."


def test_report_schema_hate_speech_and_other_description_validation() -> None:
    """Validate hate_speech reason and mandatory description (>= 5 chars) for reason='other'."""
    hate_req = ClipReportCreateRequest(reason="hate_speech")
    assert hate_req.reason == "hate_speech"
    assert hate_req.description is None

    other_ok = ClipReportCreateRequest(reason="other", description="  Motivo válido  ")
    assert other_ok.description == "Motivo válido"

    for bad_desc in (None, "   ", "abcd"):
        with pytest.raises(ValidationError):
            ClipReportCreateRequest(reason="other", description=bad_desc)


async def test_report_service_friends_privacy_and_public_response(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Return 404 for non-friends on friends-only clips and expose only safe public fields."""
    session = AsyncMock(spec=AsyncSession)
    service = ReportService(session)
    service._clip_repo = AsyncMock()
    service._report_repo = AsyncMock()

    owner = _make_user("owner")
    stranger = _make_user("stranger")
    friend = _make_user("friend")
    friends_clip = _make_clip(owner, privacy="friends")
    service._clip_repo.get_by_id.return_value = friends_clip
    payload = ClipReportCreateRequest(reason="hate_speech", description="Fala ofensiva")

    # Owner still gets 400 self-report on own friends-only clip
    with pytest.raises(AppError) as self_exc:
        await service.create_clip_report_public(friends_clip.id, payload, owner)
    assert self_exc.value.status_code == 400
    assert self_exc.value.message == "Você não pode denunciar o próprio clipe."

    # Non-friend gets 404
    monkeypatch.setattr(
        "app.services.report_service.are_friends",
        AsyncMock(return_value=False),
    )
    with pytest.raises(AppError) as hidden_exc:
        await service.create_clip_report_public(friends_clip.id, payload, stranger)
    assert hidden_exc.value.status_code == 404

    # Friend succeeds with safe public response keys
    monkeypatch.setattr(
        "app.services.report_service.are_friends",
        AsyncMock(return_value=True),
    )
    created = _make_report(friends_clip, friend)
    created.reason = "hate_speech"
    created.description = "Fala ofensiva"
    service._report_repo.has_pending_report.return_value = False
    service._report_repo.create.return_value = created

    resp = await service.create_clip_report_public(friends_clip.id, payload, friend)
    assert set(resp.model_dump().keys()) == {
        "id",
        "clip_id",
        "reason",
        "description",
        "status",
        "created_at",
    }
    assert resp.reason == "hate_speech"


async def test_admin_repo_like_escape_and_user_metrics_and_reports() -> None:
    """Verify LIKE wildcard escaping, get_user_metrics SQL aggregates, and list_user_reports."""
    assert _escape_like_term(r"50%_of\users") == r"50\%\_of\\users"

    session = AsyncMock(spec=AsyncSession)
    admin_repo = AdminRepository(session)
    report_repo = ReportRepository(session)
    user = _make_user("target")
    reporter = _make_user("reporter")
    clip = _make_clip(user)
    report = _make_report(clip, reporter)
    last_clip_at = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)

    # list_users compiles ESCAPE '\\' and escapes % and _
    zero_res = MagicMock(scalar_one=MagicMock(return_value=0))
    session.execute.side_effect = [zero_res]
    assert await admin_repo.list_users(q="foo_bar%baz") == ([], 0)
    compiled = str(
        session.execute.call_args.args[0].compile(compile_kwargs={"literal_binds": True})
    )
    assert r"%foo\_bar\%baz%" in compiled
    assert "ESCAPE" in compiled.upper()

    # get_user_metrics populated
    clips_row = MagicMock(one=MagicMock(return_value=(3, 150, 20, 5, 12_000, 90.5, last_clip_at)))
    coll_res = MagicMock(scalar_one=MagicMock(return_value=2))
    made_res = MagicMock(scalar_one=MagicMock(return_value=1))
    recv_row = MagicMock(one=MagicMock(return_value=(4, 2)))
    session.execute.side_effect = [clips_row, coll_res, made_res, recv_row]
    stats = await admin_repo.get_user_metrics(user.id)
    assert stats == UserMetricsStats(
        clips_count=3,
        total_views=150,
        total_likes_received=20,
        total_favorites_received=5,
        collections_count=2,
        storage_bytes=12_000,
        total_duration_seconds=90.5,
        last_clip_at=last_clip_at,
        reports_made_count=1,
        reports_received_count=4,
        reports_received_pending_count=2,
    )

    # list_user_reports: made (empty) and received (filtered)
    one_res = MagicMock(scalar_one=MagicMock(return_value=1))
    items_res = MagicMock()
    items_res.scalars.return_value.all.return_value = [report]
    session.execute.side_effect = [zero_res, one_res, items_res]
    assert await report_repo.list_user_reports(user.id, direction="made") == ([], 0)
    items, total = await report_repo.list_user_reports(
        user.id,
        direction="received",
        status_filter="pending",
        page=1,
        page_size=10,
    )
    assert total == 1
    assert items == [report]


async def test_admin_service_user_metrics_and_reports_unit() -> None:
    """Verify AdminService 404 guards, empty/populated metrics, and deleted-clip counterpart."""
    session = AsyncMock(spec=AsyncSession)
    storage = MagicMock(spec=StorageService)
    service = AdminService(session=session, storage_service=storage)
    service._user_repo = AsyncMock()
    service._admin_repo = AsyncMock()
    service._report_repo = AsyncMock()

    target = _make_user("target")
    reporter = _make_user("reporter")
    clip = _make_clip(target)

    # 404 when user does not exist
    service._user_repo.get_by_id.return_value = None
    with pytest.raises(AppError) as missing_metrics:
        await service.get_user_metrics(target.id)
    assert missing_metrics.value.status_code == 404

    with pytest.raises(AppError) as missing_reports:
        await service.list_user_reports(target.id, direction="made")
    assert missing_reports.value.status_code == 404

    # Empty metrics -> avg_views_per_clip=0.0, last_clip_at=None
    service._user_repo.get_by_id.return_value = target
    service._admin_repo.get_user_metrics.return_value = UserMetricsStats(
        0, 0, 0, 0, 0, 0, 0.0, None, 0, 0, 0
    )
    empty = await service.get_user_metrics(target.id)
    assert empty.avg_views_per_clip == 0.0
    assert empty.last_clip_at is None
    assert empty.user.username == "target"

    # Made report where target clip was deleted -> counterpart is None, uses snapshot title
    deleted_clip_report = _make_report(None, target)
    service._report_repo.list_user_reports.return_value = ([deleted_clip_report], 1)
    made_page = await service.list_user_reports(target.id, direction="made")
    assert made_page.total == 1
    assert made_page.items[0].counterpart is None
    assert made_page.items[0].target_title == "Clipe removido"

    # Received report -> counterpart is reporter
    recv_report = _make_report(clip, reporter)
    service._report_repo.list_user_reports.return_value = ([recv_report], 1)
    recv_page = await service.list_user_reports(target.id, direction="received")
    assert recv_page.items[0].counterpart is not None
    assert recv_page.items[0].counterpart.username == "reporter"
