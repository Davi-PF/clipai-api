"""End-to-end integration tests for clip reporting and /api/v1/admin/* moderation routes."""

from collections import defaultdict
from collections.abc import AsyncGenerator
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import jwt
import pyotp
import pytest
from fastapi import status
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import get_db
from app.core.security import (
    create_access_token,
    create_admin_step_up_token,
    encrypt_totp_secret,
    generate_totp_secret,
)
from app.main import create_app
from app.models.clip import Clip
from app.models.game import Game
from app.models.report import ClipReport
from app.models.user import RefreshToken, User
from app.repositories.admin_repository import (
    ClipsOverviewStats,
    PlatformGameStat,
    PlatformSummaryStats,
    TopCreatorStat,
    UserMetricsStats,
    UsersOverviewStats,
)
from app.routers.clips import get_storage_service
from app.services.storage_service import StorageService


class _AdminStore:
    """In-memory backing store for users, refresh tokens, clips, and reports."""

    def __init__(self) -> None:
        self.users: dict[UUID, User] = {}
        self.clips: dict[UUID, Clip] = {}
        self.reports: dict[UUID, ClipReport] = {}
        self.collections_by_user: dict[UUID, int] = defaultdict(int)
        self.friend_pairs: set[frozenset[UUID]] = set()
        self.refresh_tokens: list[RefreshToken] = []
        self.revoked_user_ids: list[UUID] = []


class _FakeUserRepo:
    def __init__(self, store: _AdminStore, _session: AsyncSession) -> None:
        self._store = store

    async def get_by_id(self, user_id: UUID) -> User | None:
        return self._store.users.get(user_id)

    async def save(self, user: User) -> User:
        user.updated_at = datetime.now(UTC)
        self._store.users[user.id] = user
        return user


class _FakeRefreshTokenRepo:
    def __init__(self, store: _AdminStore, _session: AsyncSession) -> None:
        self._store = store

    async def revoke_all_for_user(self, user_id: UUID, *, revoked_at: datetime) -> None:
        self._store.revoked_user_ids.append(user_id)
        for token in self._store.refresh_tokens:
            if token.user_id == user_id and token.revoked_at is None:
                token.revoked_at = revoked_at


class _FakeClipRepo:
    def __init__(self, store: _AdminStore, _session: AsyncSession) -> None:
        self._store = store

    async def get_by_id(
        self,
        clip_id: UUID,
        *,
        load_relations: bool = True,
    ) -> Clip | None:
        _ = load_relations
        return self._store.clips.get(clip_id)

    async def delete(self, clip: Clip) -> None:
        self._store.clips.pop(clip.id, None)
        for report in self._store.reports.values():
            if report.clip_id == clip.id:
                report.clip_id = None
                report.clip = None


class _FakeReportRepo:
    def __init__(self, store: _AdminStore, _session: AsyncSession) -> None:
        self._store = store

    async def has_pending_report(self, *, reporter_id: UUID, clip_id: UUID) -> bool:
        return any(
            r.reporter_id == reporter_id and r.clip_id == clip_id and r.status == "pending"
            for r in self._store.reports.values()
        )

    async def create(
        self,
        *,
        clip_id: UUID,
        reporter_id: UUID,
        clip_title_snapshot: str,
        clip_slug_snapshot: str,
        reason: str,
        description: str | None,
    ) -> ClipReport:
        now = datetime.now(UTC)
        report = ClipReport(
            id=uuid4(),
            clip_id=clip_id,
            reporter_id=reporter_id,
            reviewed_by_id=None,
            clip_title_snapshot=clip_title_snapshot,
            clip_slug_snapshot=clip_slug_snapshot,
            reason=reason,
            description=description,
            status="pending",
            resolution_note=None,
            resolved_at=None,
            clip=self._store.clips.get(clip_id),
            reporter=self._store.users[reporter_id],
            reviewed_by=None,
            created_at=now,
            updated_at=now,
        )
        self._store.reports[report.id] = report
        return report

    async def get_by_id(self, report_id: UUID) -> ClipReport | None:
        return self._store.reports.get(report_id)

    async def list_reports(
        self,
        *,
        status_filter: str = "pending",
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[ClipReport], int]:
        items = list(self._store.reports.values())
        if status_filter != "all":
            items = [r for r in items if r.status == status_filter]
        items.sort(key=lambda r: r.created_at, reverse=True)
        total = len(items)
        start = (page - 1) * page_size
        return items[start : start + page_size], total

    async def resolve_pending_for_clip(
        self,
        clip_id: UUID,
        *,
        reviewed_by_id: UUID,
        resolution_note: str | None,
        resolved_at: datetime,
    ) -> int:
        count = 0
        reviewer = self._store.users.get(reviewed_by_id)
        for report in self._store.reports.values():
            if report.clip_id == clip_id and report.status == "pending":
                report.status = "resolved"
                report.reviewed_by_id = reviewed_by_id
                report.reviewed_by = reviewer
                report.resolution_note = resolution_note
                report.resolved_at = resolved_at
                report.updated_at = resolved_at
                count += 1
        return count

    async def count_pending_total(self) -> int:
        return sum(1 for r in self._store.reports.values() if r.status == "pending")

    async def count_pending_by_clip_ids(self, clip_ids: list[UUID]) -> dict[UUID, int]:
        counts: dict[UUID, int] = defaultdict(int)
        id_set = set(clip_ids)
        for r in self._store.reports.values():
            if r.clip_id in id_set and r.status == "pending":
                counts[r.clip_id] += 1
        return dict(counts)

    async def count_reports_against_user_ids(self, user_ids: list[UUID]) -> dict[UUID, int]:
        counts: dict[UUID, int] = defaultdict(int)
        id_set = set(user_ids)
        for r in self._store.reports.values():
            if r.clip is not None and r.clip.user_id in id_set:
                counts[r.clip.user_id] += 1
        return dict(counts)

    async def list_user_reports(
        self,
        user_id: UUID,
        *,
        direction: str,
        status_filter: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[ClipReport], int]:
        items: list[ClipReport] = []
        for report in self._store.reports.values():
            is_made = direction == "made" and report.reporter_id == user_id
            is_received = (
                direction == "received"
                and report.clip is not None
                and report.clip.user_id == user_id
            )
            if is_made or is_received:
                items.append(report)
        if status_filter is not None:
            items = [r for r in items if r.status == status_filter]
        items.sort(key=lambda r: r.created_at, reverse=True)
        total = len(items)
        start = (page - 1) * page_size
        return items[start : start + page_size], total


class _FakeAdminRepo:
    def __init__(self, store: _AdminStore, _session: AsyncSession) -> None:
        self._store = store

    async def get_users_overview(self, *, since_24h: datetime) -> UsersOverviewStats:
        users = list(self._store.users.values())
        return UsersOverviewStats(
            total=len(users),
            active=sum(1 for u in users if u.is_active),
            suspended=sum(1 for u in users if not u.is_active),
            verified=sum(1 for u in users if u.is_email_verified),
            with_2fa=sum(1 for u in users if u.is_2fa_enabled),
            with_discord=sum(1 for u in users if u.discord_id is not None),
            new_last_24h=sum(1 for u in users if u.created_at >= since_24h),
        )

    async def get_clips_overview(self, *, since_24h: datetime) -> ClipsOverviewStats:
        clips = list(self._store.clips.values())
        return ClipsOverviewStats(
            total=len(clips),
            ready=sum(1 for c in clips if c.status == "ready"),
            pending_upload=sum(1 for c in clips if c.status == "pending_upload"),
            failed=sum(1 for c in clips if c.status == "failed"),
            new_last_24h=sum(1 for c in clips if c.created_at >= since_24h),
            total_storage_bytes=sum(c.file_size_bytes for c in clips),
        )

    async def get_platform_summary(self, *, since: datetime | None) -> PlatformSummaryStats:
        users = [u for u in self._store.users.values() if since is None or u.created_at >= since]
        clips = [
            c
            for c in self._store.clips.values()
            if c.status == "ready" and (since is None or c.created_at >= since)
        ]
        return PlatformSummaryStats(
            new_users=len(users),
            new_clips=len(clips),
            total_views=sum(c.views_count for c in clips),
            total_likes=sum(c.likes_count for c in clips),
            total_favorites=sum(c.favorites_count for c in clips),
            avg_retention_pct=78.5,
            completion_rate_pct=62.0,
        )

    async def get_daily_platform_counts(
        self,
        *,
        since: datetime | None,
    ) -> tuple[dict[date, int], dict[date, int], dict[date, int]]:
        users_by_day: dict[date, int] = defaultdict(int)
        clips_by_day: dict[date, int] = defaultdict(int)
        views_by_day: dict[date, int] = defaultdict(int)
        for u in self._store.users.values():
            if since is None or u.created_at >= since:
                users_by_day[u.created_at.astimezone(UTC).date()] += 1
        for c in self._store.clips.values():
            if c.status == "ready" and (since is None or c.created_at >= since):
                day = c.created_at.astimezone(UTC).date()
                clips_by_day[day] += 1
                views_by_day[day] += c.views_count
        return dict(users_by_day), dict(clips_by_day), dict(views_by_day)

    async def get_game_analytics(self, *, since: datetime | None) -> list[PlatformGameStat]:
        grouped: dict[tuple[UUID | None, str], list[Clip]] = defaultdict(list)
        for c in self._store.clips.values():
            if c.status == "ready" and (since is None or c.created_at >= since):
                key = (c.game_id, c.game.name if c.game else "Sem jogo")
                grouped[key].append(c)
        return [
            PlatformGameStat(
                game_id=gid,
                game_name=gname,
                clips_count=len(gclips),
                total_views=sum(c.views_count for c in gclips),
                avg_retention_pct=78.5,
            )
            for (gid, gname), gclips in grouped.items()
        ]

    async def get_top_creators(
        self,
        *,
        since: datetime | None,
        limit: int = 10,
    ) -> list[TopCreatorStat]:
        by_user: dict[UUID, list[Clip]] = defaultdict(list)
        for c in self._store.clips.values():
            if c.status == "ready" and (since is None or c.created_at >= since):
                by_user[c.user_id].append(c)
        stats = [
            TopCreatorStat(
                user=self._store.users[uid],
                clips_count=len(uclips),
                total_views=sum(c.views_count for c in uclips),
                total_likes=sum(c.likes_count for c in uclips),
            )
            for uid, uclips in by_user.items()
        ]
        stats.sort(key=lambda item: (item.total_views, item.total_likes), reverse=True)
        return stats[:limit]

    async def list_clips(
        self,
        *,
        q: str | None = None,
        privacy: str | None = None,
        clip_status: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Clip], int]:
        items = list(self._store.clips.values())
        if q and q.strip():
            term = q.strip().lower()
            items = [
                c
                for c in items
                if term in c.title.lower()
                or term in c.slug.lower()
                or term in c.author.username.lower()
            ]
        if privacy:
            items = [c for c in items if c.privacy == privacy]
        if clip_status:
            items = [c for c in items if c.status == clip_status]
        items.sort(key=lambda c: c.created_at, reverse=True)
        total = len(items)
        start = (page - 1) * page_size
        return items[start : start + page_size], total

    async def list_users(
        self,
        *,
        q: str | None = None,
        is_active: bool | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[User], int]:
        items = list(self._store.users.values())
        if q and q.strip():
            term = q.strip().lower()
            items = [
                u
                for u in items
                if term in u.username.lower()
                or term in u.email.lower()
                or (u.display_name and term in u.display_name.lower())
            ]
        if is_active is not None:
            items = [u for u in items if bool(u.is_active) is is_active]
        items.sort(key=lambda u: u.created_at, reverse=True)
        total = len(items)
        start = (page - 1) * page_size
        return items[start : start + page_size], total

    async def count_clips_by_user_ids(self, user_ids: list[UUID]) -> dict[UUID, int]:
        counts: dict[UUID, int] = defaultdict(int)
        id_set = set(user_ids)
        for c in self._store.clips.values():
            if c.user_id in id_set:
                counts[c.user_id] += 1
        return dict(counts)

    async def get_user_metrics(self, user_id: UUID) -> UserMetricsStats:
        user_clips = [c for c in self._store.clips.values() if c.user_id == user_id]
        last_clip_at = max((c.created_at for c in user_clips), default=None)
        reports_made = sum(1 for r in self._store.reports.values() if r.reporter_id == user_id)
        received = [
            r
            for r in self._store.reports.values()
            if r.clip is not None and r.clip.user_id == user_id
        ]
        received_pending = sum(1 for r in received if r.status == "pending")
        return UserMetricsStats(
            clips_count=len(user_clips),
            total_views=sum(c.views_count for c in user_clips),
            total_likes_received=sum(c.likes_count for c in user_clips),
            total_favorites_received=sum(c.favorites_count for c in user_clips),
            collections_count=self._store.collections_by_user.get(user_id, 0),
            storage_bytes=sum(c.file_size_bytes for c in user_clips),
            total_duration_seconds=round(sum(float(c.duration_seconds) for c in user_clips), 2),
            last_clip_at=last_clip_at,
            reports_made_count=reports_made,
            reports_received_count=len(received),
            reports_received_pending_count=received_pending,
        )


@pytest.fixture
def admin_test_env(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    """Provide wired FastAPI app with admin, regular users, clips, and in-memory repos."""
    store = _AdminStore()
    now = datetime.now(UTC)

    admin_totp_secret = generate_totp_secret()
    admin = User(
        id=uuid4(),
        username="admin_master",
        email="admin@clipai.com.br",
        password_hash="hashed",
        display_name="Admin Master",
        is_email_verified=True,
        is_active=True,
        is_admin=True,
        is_2fa_enabled=True,
        totp_secret_encrypted=encrypt_totp_secret(admin_totp_secret, test_settings),
        created_at=now - timedelta(days=10),
        updated_at=now,
    )
    second_admin = User(
        id=uuid4(),
        username="admin_mod",
        email="mod@clipai.com.br",
        password_hash="hashed",
        display_name="Admin Mod",
        is_email_verified=True,
        is_active=True,
        is_admin=True,
        is_2fa_enabled=False,
        created_at=now - timedelta(days=5),
        updated_at=now,
    )
    creator = User(
        id=uuid4(),
        username="fallen_br",
        email="fallen@clipai.com.br",
        password_hash="hashed",
        display_name="FalleN",
        discord_id="123456789",
        discord_username="fallen_disc",
        is_email_verified=True,
        is_active=True,
        is_admin=False,
        is_2fa_enabled=False,
        created_at=now - timedelta(hours=4),
        updated_at=now,
    )
    reporter = User(
        id=uuid4(),
        username="fer_br",
        email="fer@clipai.com.br",
        password_hash="hashed",
        display_name="fer",
        is_email_verified=True,
        is_active=True,
        is_admin=False,
        is_2fa_enabled=False,
        created_at=now - timedelta(days=2),
        updated_at=now,
    )
    unverified = User(
        id=uuid4(),
        username="novato",
        email="novato@clipai.com.br",
        password_hash="hashed",
        display_name="Novato",
        is_email_verified=False,
        is_active=True,
        is_admin=False,
        is_2fa_enabled=False,
        created_at=now - timedelta(days=3),
        updated_at=now,
    )
    for user in (admin, second_admin, creator, reporter, unverified):
        store.users[user.id] = user

    store.refresh_tokens.append(
        RefreshToken(
            id=uuid4(),
            user_id=creator.id,
            token_hash="a" * 64,
            family_id=uuid4(),
            expires_at=now + timedelta(days=7),
            revoked_at=None,
            created_at=now,
        )
    )

    cs2 = Game(id=uuid4(), name="CS2", slug="cs2", created_at=now)

    def _add_clip(
        title: str,
        *,
        status_val: str = "ready",
        privacy: str = "public",
        views: int = 100,
    ) -> Clip:
        cid = uuid4()
        clip = Clip(
            id=cid,
            slug=f"c-{cid.hex[:8]}",
            user_id=creator.id,
            game_id=cs2.id,
            title=title,
            description="Highlight",
            status=status_val,
            privacy=privacy,
            video_object_key=f"clips/{creator.id}/{cid}/video.mp4",
            thumbnail_object_key=f"clips/{creator.id}/{cid}/thumb.webp",
            file_size_bytes=8_000_000,
            duration_seconds=Decimal("25.00"),
            mime_type="video/mp4",
            technical_metadata={},
            views_count=views,
            likes_count=12,
            favorites_count=3,
            author=creator,
            game=cs2,
            tags=[],
            created_at=now - timedelta(hours=2),
            updated_at=now,
        )
        store.clips[cid] = clip
        return clip

    clip_1 = _add_clip("Ace Mirage", views=150)
    clip_2 = _add_clip("Clutch Inferno", views=80)
    clip_pending = _add_clip("Enviando ainda", status_val="pending_upload", views=0)

    monkeypatch.setattr("app.core.dependencies.UserRepository", lambda s: _FakeUserRepo(store, s))
    monkeypatch.setattr(
        "app.services.user_service.UserRepository", lambda s: _FakeUserRepo(store, s)
    )
    monkeypatch.setattr(
        "app.services.report_service.ClipRepository", lambda s: _FakeClipRepo(store, s)
    )
    monkeypatch.setattr(
        "app.services.report_service.ReportRepository", lambda s: _FakeReportRepo(store, s)
    )

    async def _fake_are_friends(_session: AsyncSession, a: UUID, b: UUID) -> bool:
        return frozenset({a, b}) in store.friend_pairs

    monkeypatch.setattr("app.services.report_service.are_friends", _fake_are_friends)
    monkeypatch.setattr(
        "app.services.admin_service.AdminRepository", lambda s: _FakeAdminRepo(store, s)
    )
    monkeypatch.setattr(
        "app.services.admin_service.ReportRepository", lambda s: _FakeReportRepo(store, s)
    )
    monkeypatch.setattr(
        "app.services.admin_service.ClipRepository", lambda s: _FakeClipRepo(store, s)
    )
    monkeypatch.setattr(
        "app.services.admin_service.UserRepository", lambda s: _FakeUserRepo(store, s)
    )
    monkeypatch.setattr(
        "app.services.admin_service.RefreshTokenRepository",
        lambda s: _FakeRefreshTokenRepo(store, s),
    )
    monkeypatch.setattr(
        "app.services.admin_service.check_database_connection",
        AsyncMock(return_value=True),
    )

    storage_mock = MagicMock(spec=StorageService)
    storage_mock.build_public_url.side_effect = lambda key: f"https://cdn.clipai.test/{key}"
    storage_mock.delete_objects = AsyncMock()

    application = create_app(settings=test_settings)
    db_session = AsyncMock(spec=AsyncSession)

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    application.dependency_overrides[get_db] = _override_get_db
    application.dependency_overrides[get_storage_service] = lambda: storage_mock

    def _headers(user: User) -> dict[str, str]:
        return {"Authorization": f"Bearer {create_access_token(user.id, test_settings)}"}

    def _admin_step_up_headers(user: User) -> dict[str, str]:
        step_up_token, _ = create_admin_step_up_token(user.id, test_settings)
        return {
            **_headers(user),
            "X-Admin-Step-Up": step_up_token,
        }

    return {
        "app": application,
        "settings": test_settings,
        "store": store,
        "storage": storage_mock,
        "admin": admin,
        "admin_totp_secret": admin_totp_secret,
        "second_admin": second_admin,
        "creator": creator,
        "reporter": reporter,
        "clip_1": clip_1,
        "clip_2": clip_2,
        "clip_pending": clip_pending,
        "admin_headers": _admin_step_up_headers(admin),
        "admin_bearer_headers": _headers(admin),
        "second_admin_bearer_headers": _headers(second_admin),
        "creator_headers": _headers(creator),
        "reporter_headers": _headers(reporter),
        "unverified_headers": _headers(unverified),
    }


async def test_admin_rbac_guard_and_is_admin_exposure(admin_test_env: dict[str, Any]) -> None:
    """Block anonymous (401) and non-admin (403) users and protect is_admin on PATCH /users/me."""
    app = admin_test_env["app"]
    admin_headers = admin_test_env["admin_headers"]
    creator_headers = admin_test_env["creator_headers"]

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # /auth/me and /users/me expose is_admin accurately
        admin_me = await client.get("/api/v1/auth/me", headers=admin_headers)
        assert admin_me.status_code == 200
        assert admin_me.json()["is_admin"] is True

        user_me = await client.get("/api/v1/users/me", headers=creator_headers)
        assert user_me.status_code == 200
        assert user_me.json()["is_admin"] is False

        # Attempting to self-escalate via PATCH /users/me is ignored
        escalate = await client.patch(
            "/api/v1/users/me",
            headers=creator_headers,
            json={"display_name": "FalleN Pro", "is_admin": True},
        )
        assert escalate.status_code == 200
        assert escalate.json()["is_admin"] is False

        # All /api/v1/admin/* endpoints reject anonymous (401) and regular user (403 PT-BR)
        for path in (
            "/api/v1/admin/overview",
            "/api/v1/admin/analytics",
            "/api/v1/admin/reports",
            "/api/v1/admin/clips",
            "/api/v1/admin/users",
        ):
            assert (await client.get(path)).status_code == status.HTTP_401_UNAUTHORIZED
            forbid = await client.get(path, headers=creator_headers)
            assert forbid.status_code == status.HTTP_403_FORBIDDEN
            assert forbid.json()["error"]["code"] == "FORBIDDEN"
            assert forbid.json()["error"]["message"] == "Acesso restrito a administradores."


async def test_clip_report_creation_guards_duplicates_and_moderation_flow(
    admin_test_env: dict[str, Any],
) -> None:
    """Verify report creation rules, admin queue review (dismiss, hide, delete + R2 cleanup)."""
    app = admin_test_env["app"]
    store: _AdminStore = admin_test_env["store"]
    storage: MagicMock = admin_test_env["storage"]
    admin_headers = admin_test_env["admin_headers"]
    creator_headers = admin_test_env["creator_headers"]
    reporter_headers = admin_test_env["reporter_headers"]
    unverified_headers = admin_test_env["unverified_headers"]
    clip_1: Clip = admin_test_env["clip_1"]
    clip_2: Clip = admin_test_env["clip_2"]
    clip_pending: Clip = admin_test_env["clip_pending"]

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # Unverified user -> 403 EMAIL_NOT_VERIFIED
        unver = await client.post(
            f"/api/v1/clips/{clip_1.id}/report",
            headers=unverified_headers,
            json={"reason": "spam"},
        )
        assert unver.status_code == status.HTTP_403_FORBIDDEN
        assert unver.json()["error"]["code"] == "EMAIL_NOT_VERIFIED"

        # Non-ready clip -> 404
        not_ready = await client.post(
            f"/api/v1/clips/{clip_pending.id}/report",
            headers=reporter_headers,
            json={"reason": "spam"},
        )
        assert not_ready.status_code == status.HTTP_404_NOT_FOUND

        # Self-report -> 400
        self_rep = await client.post(
            f"/api/v1/clips/{clip_1.id}/report",
            headers=creator_headers,
            json={"reason": "spam"},
        )
        assert self_rep.status_code == status.HTTP_400_BAD_REQUEST
        assert "próprio clipe" in self_rep.json()["error"]["message"].lower()

        # Valid report -> 201 Created
        rep_1 = await client.post(
            f"/api/v1/clips/{clip_1.id}/report",
            headers=reporter_headers,
            json={"reason": "inappropriate_content", "description": "Áudio ofensivo"},
        )
        assert rep_1.status_code == status.HTTP_201_CREATED
        rep_1_data = rep_1.json()
        assert rep_1_data["status"] == "pending"
        assert rep_1_data["clip_title_snapshot"] == clip_1.title
        assert rep_1_data["clip_slug_snapshot"] == clip_1.slug

        # Duplicate pending report by same user -> 409 CONFLICT
        dup = await client.post(
            f"/api/v1/clips/{clip_1.id}/report",
            headers=reporter_headers,
            json={"reason": "spam"},
        )
        assert dup.status_code == status.HTTP_409_CONFLICT
        assert dup.json()["error"]["code"] == "CONFLICT"

        # Report clip_2 as well to test hide & delete actions
        rep_2 = await client.post(
            f"/api/v1/clips/{clip_2.id}/report",
            headers=reporter_headers,
            json={"reason": "copyright", "description": "Música protegida"},
        )
        assert rep_2.status_code == status.HTTP_201_CREATED
        rep_2_id = rep_2.json()["id"]

        # Admin lists pending reports
        queue = await client.get("/api/v1/admin/reports", headers=admin_headers)
        assert queue.status_code == 200
        assert queue.json()["total"] == 2

        # Dismiss rep_1 -> status='dismissed', re-reviewing fails with 400
        dismiss = await client.patch(
            f"/api/v1/admin/reports/{rep_1_data['id']}",
            headers=admin_headers,
            json={"action": "dismiss", "resolution_note": "Sem violação detectada"},
        )
        assert dismiss.status_code == 200
        assert dismiss.json()["status"] == "dismissed"
        assert dismiss.json()["reviewed_by"]["username"] == "admin_master"

        re_review = await client.patch(
            f"/api/v1/admin/reports/{rep_1_data['id']}",
            headers=admin_headers,
            json={"action": "dismiss"},
        )
        assert re_review.status_code == 400

        # Resolve hide clip on rep_2 -> clip_2 becomes unlisted
        hide = await client.patch(
            f"/api/v1/admin/reports/{rep_2_id}",
            headers=admin_headers,
            json={"action": "resolve_hide_clip", "resolution_note": "Movido para unlisted"},
        )
        assert hide.status_code == 200
        assert hide.json()["status"] == "resolved"
        assert store.clips[clip_2.id].privacy == "unlisted"

        # New report on clip_1 (now allowed because previous was dismissed) -> resolve_delete_clip
        rep_del = await client.post(
            f"/api/v1/clips/{clip_1.id}/report",
            headers=reporter_headers,
            json={"reason": "harassment"},
        )
        assert rep_del.status_code == 201
        expected_keys = [clip_1.video_object_key, clip_1.thumbnail_object_key]

        del_review = await client.patch(
            f"/api/v1/admin/reports/{rep_del.json()['id']}",
            headers=admin_headers,
            json={"action": "resolve_delete_clip", "resolution_note": "Removido pela moderação"},
        )
        assert del_review.status_code == 200
        assert del_review.json()["status"] == "resolved"
        assert del_review.json()["clip"] is None
        assert del_review.json()["clip_title_snapshot"] == clip_1.title
        assert clip_1.id not in store.clips
        storage.delete_objects.assert_awaited_once_with(expected_keys)


async def test_admin_overview_analytics_clips_and_user_suspension(
    admin_test_env: dict[str, Any],
) -> None:
    """Verify overview KPIs, platform analytics, clip moderation, and user suspension flow."""
    app = admin_test_env["app"]
    store: _AdminStore = admin_test_env["store"]
    storage: MagicMock = admin_test_env["storage"]
    admin: User = admin_test_env["admin"]
    second_admin: User = admin_test_env["second_admin"]
    creator: User = admin_test_env["creator"]
    clip_2: Clip = admin_test_env["clip_2"]
    admin_headers = admin_test_env["admin_headers"]
    creator_headers = admin_test_env["creator_headers"]

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # 1. Overview KPIs
        ov_resp = await client.get("/api/v1/admin/overview", headers=admin_headers)
        assert ov_resp.status_code == 200
        ov = ov_resp.json()
        assert ov["users"]["total"] == 5
        assert ov["users"]["active"] == 5
        assert ov["users"]["verified"] == 4
        assert ov["users"]["with_2fa"] == 1
        assert ov["users"]["with_discord"] == 1
        assert ov["clips"]["total"] == 3
        assert ov["clips"]["ready"] == 2
        assert ov["clips"]["pending_upload"] == 1
        assert ov["clips"]["total_storage_bytes"] == 24_000_000
        assert ov["system"] == {"api_status": "ok", "database": "connected"}

        # 2. Global Analytics
        an_resp = await client.get(
            "/api/v1/admin/analytics",
            params={"period": "7d"},
            headers=admin_headers,
        )
        assert an_resp.status_code == 200
        an = an_resp.json()
        assert an["period"] == "7d"
        assert an["summary"]["new_clips"] == 2
        assert an["summary"]["total_views"] == 230
        assert len(an["daily_series"]) == 7
        assert an["by_game"][0]["game_name"] == "CS2"
        assert an["top_creators"][0]["username"] == "fallen_br"

        # 3. Admin Clips: list, force privacy, delete (DB + R2)
        clips_list = await client.get(
            "/api/v1/admin/clips",
            params={"q": "Inferno", "status": "ready"},
            headers=admin_headers,
        )
        assert clips_list.status_code == 200
        assert clips_list.json()["total"] == 1
        assert clips_list.json()["items"][0]["id"] == str(clip_2.id)

        priv_resp = await client.patch(
            f"/api/v1/admin/clips/{clip_2.id}/privacy",
            headers=admin_headers,
            json={"privacy": "unlisted"},
        )
        assert priv_resp.status_code == 200
        assert priv_resp.json()["privacy"] == "unlisted"

        del_clip_resp = await client.delete(
            f"/api/v1/admin/clips/{clip_2.id}",
            headers=admin_headers,
        )
        assert del_clip_resp.status_code == status.HTTP_204_NO_CONTENT
        assert clip_2.id not in store.clips
        storage.delete_objects.assert_awaited_with(
            [clip_2.video_object_key, clip_2.thumbnail_object_key]
        )

        # 4. Admin Users: list, self-suspend 400, suspend other admin 403, suspend & reactivate
        users_list = await client.get(
            "/api/v1/admin/users",
            params={"q": "fallen", "is_active": True},
            headers=admin_headers,
        )
        assert users_list.status_code == 200
        assert users_list.json()["total"] == 1
        assert users_list.json()["items"][0]["username"] == "fallen_br"

        self_susp = await client.patch(
            f"/api/v1/admin/users/{admin.id}/status",
            headers=admin_headers,
            json={"is_active": False},
        )
        assert self_susp.status_code == status.HTTP_400_BAD_REQUEST

        other_admin_susp = await client.patch(
            f"/api/v1/admin/users/{second_admin.id}/status",
            headers=admin_headers,
            json={"is_active": False},
        )
        assert other_admin_susp.status_code == status.HTTP_403_FORBIDDEN

        susp_resp = await client.patch(
            f"/api/v1/admin/users/{creator.id}/status",
            headers=admin_headers,
            json={"is_active": False},
        )
        assert susp_resp.status_code == 200
        assert susp_resp.json()["is_active"] is False
        assert creator.id in store.revoked_user_ids
        assert store.refresh_tokens[0].revoked_at is not None

        # Suspended user is immediately rejected on authenticated endpoints
        blocked = await client.get("/api/v1/users/me", headers=creator_headers)
        assert blocked.status_code == status.HTTP_401_UNAUTHORIZED

        # Reactivate user restores access
        react_resp = await client.patch(
            f"/api/v1/admin/users/{creator.id}/status",
            headers=admin_headers,
            json={"is_active": True},
        )
        assert react_resp.status_code == 200
        assert react_resp.json()["is_active"] is True
        restored = await client.get("/api/v1/users/me", headers=creator_headers)
        assert restored.status_code == 200


async def test_admin_step_up_issuance_refresh_expiration_and_cors(
    admin_test_env: dict[str, Any],
) -> None:
    """Verify CORS preflight, 2FA step-up issuance, 30s TTL guard, and refresh lifecycle."""
    app = admin_test_env["app"]
    settings: Settings = admin_test_env["settings"]
    admin: User = admin_test_env["admin"]
    second_admin: User = admin_test_env["second_admin"]
    creator: User = admin_test_env["creator"]
    clip_1: Clip = admin_test_env["clip_1"]
    admin_totp_secret: str = admin_test_env["admin_totp_secret"]
    admin_bearer_headers = admin_test_env["admin_bearer_headers"]
    second_admin_bearer_headers = admin_test_env["second_admin_bearer_headers"]
    creator_headers = admin_test_env["creator_headers"]

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # 1. CORS preflight explicitly allows X-Admin-Step-Up
        preflight = await client.options(
            "/api/v1/admin/overview",
            headers={
                "Origin": "http://localhost:3000",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "Authorization, X-Admin-Step-Up",
            },
        )
        assert preflight.status_code == status.HTTP_200_OK
        allowed_headers = preflight.headers.get("access-control-allow-headers", "")
        assert "x-admin-step-up" in allowed_headers.lower()

        # 2. POST /api/v1/admin/step-up guards: anonymous (401), non-admin (403), invalid body (422)
        anon_step_up = await client.post("/api/v1/admin/step-up", json={"code": "123456"})
        assert anon_step_up.status_code == status.HTTP_401_UNAUTHORIZED

        non_admin_step_up = await client.post(
            "/api/v1/admin/step-up",
            headers=creator_headers,
            json={"code": "123456"},
        )
        assert non_admin_step_up.status_code == status.HTTP_403_FORBIDDEN
        assert non_admin_step_up.json()["error"]["code"] == "FORBIDDEN"

        bad_format = await client.post(
            "/api/v1/admin/step-up",
            headers=admin_bearer_headers,
            json={"code": "12ab"},
        )
        assert bad_format.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

        # 3. Admin without 2FA enabled -> 403 ADMIN_2FA_NOT_ENABLED
        no_2fa = await client.post(
            "/api/v1/admin/step-up",
            headers=second_admin_bearer_headers,
            json={"code": "123456"},
        )
        assert no_2fa.status_code == status.HTTP_403_FORBIDDEN
        assert no_2fa.json()["error"]["code"] == "ADMIN_2FA_NOT_ENABLED"
        assert (
            no_2fa.json()["error"]["message"]
            == "Ative o 2FA na sua conta antes de aceder ao painel administrativo."
        )

        # 4. Admin with invalid TOTP code -> 403 INVALID_ADMIN_2FA_CODE
        valid_totp = pyotp.TOTP(admin_totp_secret).now()
        wrong_totp = "000000" if valid_totp != "000000" else "999999"
        invalid_code_resp = await client.post(
            "/api/v1/admin/step-up",
            headers=admin_bearer_headers,
            json={"code": wrong_totp},
        )
        assert invalid_code_resp.status_code == status.HTTP_403_FORBIDDEN
        assert invalid_code_resp.json()["error"]["code"] == "INVALID_ADMIN_2FA_CODE"
        assert invalid_code_resp.json()["error"]["message"] == "Código 2FA inválido ou expirado."

        # 5. Protected /api/v1/admin/* routes reject missing X-Admin-Step-Up (403)
        protected_checks = [
            ("GET", "/api/v1/admin/overview", None),
            ("GET", "/api/v1/admin/analytics", None),
            ("GET", "/api/v1/admin/reports", None),
            ("PATCH", f"/api/v1/admin/reports/{uuid4()}", {"action": "dismiss"}),
            ("GET", "/api/v1/admin/clips", None),
            ("PATCH", f"/api/v1/admin/clips/{clip_1.id}/privacy", {"privacy": "unlisted"}),
            ("DELETE", f"/api/v1/admin/clips/{clip_1.id}", None),
            ("GET", "/api/v1/admin/users", None),
            ("PATCH", f"/api/v1/admin/users/{creator.id}/status", {"is_active": False}),
        ]
        for method, path, body in protected_checks:
            blocked = await client.request(method, path, headers=admin_bearer_headers, json=body)
            assert blocked.status_code == status.HTTP_403_FORBIDDEN
            assert blocked.json()["error"]["code"] == "ADMIN_STEP_UP_REQUIRED"
            assert (
                blocked.json()["error"]["message"]
                == "Verificação 2FA obrigatória ou sessão administrativa expirada."
            )

        # 6. Valid PyOTP code issues camelCase 30s step-up JWT
        step_up_resp = await client.post(
            "/api/v1/admin/step-up",
            headers=admin_bearer_headers,
            json={"code": valid_totp},
        )
        assert step_up_resp.status_code == status.HTTP_200_OK
        step_up_body = step_up_resp.json()
        assert set(step_up_body.keys()) == {"stepUpToken", "expiresInSeconds", "expiresAt"}
        assert step_up_body["expiresInSeconds"] == 30
        expires_at = datetime.fromisoformat(step_up_body["expiresAt"])
        assert expires_at.tzinfo is not None

        decoded = jwt.decode(
            step_up_body["stepUpToken"],
            settings.jwt_secret_key.get_secret_value(),
            algorithms=[settings.jwt_algorithm],
        )
        assert decoded["sub"] == str(admin.id)
        assert decoded["purpose"] == "admin_step_up"
        assert decoded["exp"] - decoded["iat"] == 30

        # Valid X-Admin-Step-Up unlocks protected admin routes
        unlocked = await client.get(
            "/api/v1/admin/overview",
            headers={**admin_bearer_headers, "X-Admin-Step-Up": step_up_body["stepUpToken"]},
        )
        assert unlocked.status_code == status.HTTP_200_OK

        # 7. Token with sub of another user is rejected on protected routes
        other_admin_token, _ = create_admin_step_up_token(second_admin.id, settings)
        wrong_sub_resp = await client.get(
            "/api/v1/admin/overview",
            headers={**admin_bearer_headers, "X-Admin-Step-Up": other_admin_token},
        )
        assert wrong_sub_resp.status_code == status.HTTP_403_FORBIDDEN
        assert wrong_sub_resp.json()["error"]["code"] == "ADMIN_STEP_UP_REQUIRED"

        # 8. Expired token (after 30s) is rejected on protected routes
        expired_token, _ = create_admin_step_up_token(
            admin.id,
            settings,
            now=datetime.now(UTC) - timedelta(seconds=31),
        )
        expired_route_resp = await client.get(
            "/api/v1/admin/overview",
            headers={**admin_bearer_headers, "X-Admin-Step-Up": expired_token},
        )
        assert expired_route_resp.status_code == status.HTTP_403_FORBIDDEN
        assert expired_route_resp.json()["error"]["code"] == "ADMIN_STEP_UP_REQUIRED"

        # 9. POST /api/v1/admin/step-up/refresh guards and 30s renewal
        anon_refresh = await client.post("/api/v1/admin/step-up/refresh")
        assert anon_refresh.status_code == status.HTTP_401_UNAUTHORIZED

        non_admin_refresh = await client.post(
            "/api/v1/admin/step-up/refresh",
            headers=creator_headers,
        )
        assert non_admin_refresh.status_code == status.HTTP_403_FORBIDDEN
        assert non_admin_refresh.json()["error"]["code"] == "FORBIDDEN"

        refresh_missing = await client.post(
            "/api/v1/admin/step-up/refresh",
            headers=admin_bearer_headers,
        )
        assert refresh_missing.status_code == status.HTTP_403_FORBIDDEN
        assert refresh_missing.json()["error"]["code"] == "ADMIN_STEP_UP_REQUIRED"
        assert refresh_missing.json()["error"]["message"] == "Sessão administrativa expirada."

        refresh_expired = await client.post(
            "/api/v1/admin/step-up/refresh",
            headers={**admin_bearer_headers, "X-Admin-Step-Up": expired_token},
        )
        assert refresh_expired.status_code == status.HTTP_403_FORBIDDEN
        assert refresh_expired.json()["error"]["code"] == "ADMIN_STEP_UP_REQUIRED"
        assert refresh_expired.json()["error"]["message"] == "Sessão administrativa expirada."

        refresh_wrong_sub = await client.post(
            "/api/v1/admin/step-up/refresh",
            headers={**admin_bearer_headers, "X-Admin-Step-Up": other_admin_token},
        )
        assert refresh_wrong_sub.status_code == status.HTTP_403_FORBIDDEN
        assert refresh_wrong_sub.json()["error"]["code"] == "ADMIN_STEP_UP_REQUIRED"

        refresh_ok = await client.post(
            "/api/v1/admin/step-up/refresh",
            headers={**admin_bearer_headers, "X-Admin-Step-Up": step_up_body["stepUpToken"]},
        )
        assert refresh_ok.status_code == status.HTTP_200_OK
        refreshed_body = refresh_ok.json()
        assert set(refreshed_body.keys()) == {"stepUpToken", "expiresInSeconds", "expiresAt"}
        assert refreshed_body["expiresInSeconds"] == 30
        assert refreshed_body["stepUpToken"] != step_up_body["stepUpToken"]

        # Renewed token works on protected admin routes
        after_refresh = await client.get(
            "/api/v1/admin/overview",
            headers={**admin_bearer_headers, "X-Admin-Step-Up": refreshed_body["stepUpToken"]},
        )
        assert after_refresh.status_code == status.HTTP_200_OK


async def test_public_clip_reports_endpoint_end_to_end(admin_test_env: dict[str, Any]) -> None:
    """Verify POST /api/v1/clips/{clip_id}/reports guards, validation, privacy, and safe output."""
    app = admin_test_env["app"]
    store: _AdminStore = admin_test_env["store"]
    creator: User = admin_test_env["creator"]
    clip_1: Clip = admin_test_env["clip_1"]
    clip_pending: Clip = admin_test_env["clip_pending"]
    creator_headers = admin_test_env["creator_headers"]
    reporter_headers = admin_test_env["reporter_headers"]
    unverified_headers = admin_test_env["unverified_headers"]

    now = datetime.now(UTC)
    friends_clip_id = uuid4()
    friends_clip = Clip(
        id=friends_clip_id,
        slug=f"fr-{friends_clip_id.hex[:8]}",
        user_id=creator.id,
        game_id=None,
        title="Clipe Só Amigos",
        description=None,
        status="ready",
        privacy="friends",
        video_object_key=f"clips/{creator.id}/{friends_clip_id}/video.mp4",
        thumbnail_object_key=None,
        file_size_bytes=1_000_000,
        duration_seconds=Decimal("10.00"),
        mime_type="video/mp4",
        technical_metadata={},
        views_count=5,
        likes_count=0,
        favorites_count=0,
        author=creator,
        game=None,
        tags=[],
        created_at=now,
        updated_at=now,
    )
    store.clips[friends_clip_id] = friends_clip

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # 401 unauthenticated
        anon = await client.post(f"/api/v1/clips/{clip_1.id}/reports", json={"reason": "spam"})
        assert anon.status_code == status.HTTP_401_UNAUTHORIZED

        # 404 missing, pending, and friends-only for non-friend
        missing = await client.post(
            f"/api/v1/clips/{uuid4()}/reports",
            headers=reporter_headers,
            json={"reason": "spam"},
        )
        assert missing.status_code == status.HTTP_404_NOT_FOUND

        pending = await client.post(
            f"/api/v1/clips/{clip_pending.id}/reports",
            headers=reporter_headers,
            json={"reason": "spam"},
        )
        assert pending.status_code == status.HTTP_404_NOT_FOUND

        not_friend = await client.post(
            f"/api/v1/clips/{friends_clip_id}/reports",
            headers=reporter_headers,
            json={"reason": "spam"},
        )
        assert not_friend.status_code == status.HTTP_404_NOT_FOUND

        # 400 self-report
        self_rep = await client.post(
            f"/api/v1/clips/{clip_1.id}/reports",
            headers=creator_headers,
            json={"reason": "spam"},
        )
        assert self_rep.status_code == status.HTTP_400_BAD_REQUEST
        assert self_rep.json()["error"]["message"] == "Você não pode denunciar o próprio clipe."

        # 422 invalid reason and reason='other' without valid description
        bad_reason = await client.post(
            f"/api/v1/clips/{clip_1.id}/reports",
            headers=reporter_headers,
            json={"reason": "unknown"},
        )
        assert bad_reason.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

        other_missing = await client.post(
            f"/api/v1/clips/{clip_1.id}/reports",
            headers=reporter_headers,
            json={"reason": "other"},
        )
        assert other_missing.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

        other_short = await client.post(
            f"/api/v1/clips/{clip_1.id}/reports",
            headers=reporter_headers,
            json={"reason": "other", "description": "  abc "},
        )
        assert other_short.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

        # 201 created with hate_speech and safe response fields only
        created = await client.post(
            f"/api/v1/clips/{clip_1.id}/reports",
            headers=reporter_headers,
            json={"reason": "hate_speech", "description": "  Discurso ofensivo  "},
        )
        assert created.status_code == status.HTTP_201_CREATED
        body = created.json()
        assert set(body.keys()) == {
            "id",
            "clip_id",
            "reason",
            "description",
            "status",
            "created_at",
        }
        assert body["reason"] == "hate_speech"
        assert body["description"] == "Discurso ofensivo"
        assert body["status"] == "pending"

        # 409 duplicate pending
        dup = await client.post(
            f"/api/v1/clips/{clip_1.id}/reports",
            headers=reporter_headers,
            json={"reason": "spam"},
        )
        assert dup.status_code == status.HTTP_409_CONFLICT

        # 201 for reason='other' with >= 5 chars and authenticated unverified user
        other_ok = await client.post(
            f"/api/v1/clips/{clip_1.id}/reports",
            headers=unverified_headers,
            json={"reason": "other", "description": "Conteúdo suspeito"},
        )
        assert other_ok.status_code == status.HTTP_201_CREATED

        # 6th request by same reporter hits rate limit (5 req / 15 min)
        rate_limited = await client.post(
            f"/api/v1/clips/{friends_clip_id}/reports",
            headers=reporter_headers,
            json={"reason": "spam"},
        )
        assert rate_limited.status_code == status.HTTP_429_TOO_MANY_REQUESTS

        # Friend can report friends-only clip (using a separate authenticated user)
        second_admin: User = admin_test_env["second_admin"]
        second_admin_headers = admin_test_env["second_admin_bearer_headers"]
        store.friend_pairs.add(frozenset({creator.id, second_admin.id}))
        friend_ok = await client.post(
            f"/api/v1/clips/{friends_clip_id}/reports",
            headers=second_admin_headers,
            json={"reason": "spam"},
        )
        assert friend_ok.status_code == status.HTTP_201_CREATED


def _seed_user_report_fixtures(
    store: _AdminStore,
    creator: User,
    reporter: User,
    clip_1: Clip,
    clip_2: Clip,
) -> tuple[ClipReport, ClipReport, ClipReport]:
    """Seed one clip for reporter plus pending, resolved, and made reports for creator."""
    now = datetime.now(UTC)
    store.collections_by_user[creator.id] = 2

    rep_clip_id = uuid4()
    rep_clip = Clip(
        id=rep_clip_id,
        slug=f"r-{rep_clip_id.hex[:8]}",
        user_id=reporter.id,
        game_id=None,
        title="Clip do Reporter",
        description=None,
        status="ready",
        privacy="public",
        video_object_key=f"clips/{reporter.id}/{rep_clip_id}/video.mp4",
        thumbnail_object_key=None,
        file_size_bytes=2_000_000,
        duration_seconds=Decimal("15.00"),
        mime_type="video/mp4",
        technical_metadata={},
        views_count=10,
        likes_count=1,
        favorites_count=0,
        author=reporter,
        game=None,
        tags=[],
        created_at=now - timedelta(hours=3),
        updated_at=now,
    )
    store.clips[rep_clip_id] = rep_clip

    r_pending = ClipReport(
        id=uuid4(),
        clip_id=clip_1.id,
        reporter_id=reporter.id,
        reviewed_by_id=None,
        clip_title_snapshot=clip_1.title,
        clip_slug_snapshot=clip_1.slug,
        reason="hate_speech",
        description="Pendente",
        status="pending",
        resolution_note=None,
        resolved_at=None,
        clip=clip_1,
        reporter=reporter,
        reviewed_by=None,
        created_at=now - timedelta(minutes=10),
        updated_at=now,
    )
    r_resolved = ClipReport(
        id=uuid4(),
        clip_id=clip_2.id,
        reporter_id=reporter.id,
        reviewed_by_id=None,
        clip_title_snapshot=clip_2.title,
        clip_slug_snapshot=clip_2.slug,
        reason="spam",
        description="Resolvida",
        status="resolved",
        resolution_note="OK",
        resolved_at=now - timedelta(minutes=5),
        clip=clip_2,
        reporter=reporter,
        reviewed_by=None,
        created_at=now - timedelta(minutes=20),
        updated_at=now,
    )
    r_made = ClipReport(
        id=uuid4(),
        clip_id=rep_clip.id,
        reporter_id=creator.id,
        reviewed_by_id=None,
        clip_title_snapshot=rep_clip.title,
        clip_slug_snapshot=rep_clip.slug,
        reason="copyright",
        description="Feita pelo creator",
        status="dismissed",
        resolution_note=None,
        resolved_at=now - timedelta(minutes=1),
        clip=rep_clip,
        reporter=creator,
        reviewed_by=None,
        created_at=now - timedelta(minutes=15),
        updated_at=now,
    )
    for rep in (r_pending, r_resolved, r_made):
        store.reports[rep.id] = rep
    return r_pending, r_resolved, r_made


async def test_admin_users_metrics_and_reports_endpoints(admin_test_env: dict[str, Any]) -> None:
    """Verify RBAC, pagination, sensitive-field exclusion, metrics, and made/received reports."""
    app = admin_test_env["app"]
    store: _AdminStore = admin_test_env["store"]
    creator: User = admin_test_env["creator"]
    reporter: User = admin_test_env["reporter"]
    clip_1: Clip = admin_test_env["clip_1"]
    clip_2: Clip = admin_test_env["clip_2"]
    admin_headers = admin_test_env["admin_headers"]
    admin_bearer_headers = admin_test_env["admin_bearer_headers"]
    creator_headers = admin_test_env["creator_headers"]

    r_pending, r_resolved, r_made = _seed_user_report_fixtures(
        store, creator, reporter, clip_1, clip_2
    )

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # 1. RBAC: 401, 403 non-admin, and 403 missing step-up on all 3 endpoints
        for path in (
            "/api/v1/admin/users",
            f"/api/v1/admin/users/{creator.id}/metrics",
            f"/api/v1/admin/users/{creator.id}/reports?direction=made",
        ):
            assert (await client.get(path)).status_code == status.HTTP_401_UNAUTHORIZED
            assert (
                await client.get(path, headers=creator_headers)
            ).status_code == status.HTTP_403_FORBIDDEN
            assert (
                await client.get(path, headers=admin_bearer_headers)
            ).status_code == status.HTTP_403_FORBIDDEN

        # 2. /admin/users pagination, page_size=100 allowed, 101 rejected, no sensitive fields
        page_ok = await client.get(
            "/api/v1/admin/users",
            params={"page": 1, "page_size": 100},
            headers=admin_headers,
        )
        assert page_ok.status_code == status.HTTP_200_OK
        first_user = page_ok.json()["items"][0]
        for secret_key in (
            "password_hash",
            "hashed_password",
            "totp_secret_encrypted",
            "totp_backup_codes",
        ):
            assert secret_key not in first_user

        page_too_big = await client.get(
            "/api/v1/admin/users",
            params={"page_size": 101},
            headers=admin_headers,
        )
        assert page_too_big.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

        # 3. /metrics: 404 unknown, populated creator, empty user (admin)
        m_missing = await client.get(
            f"/api/v1/admin/users/{uuid4()}/metrics",
            headers=admin_headers,
        )
        assert m_missing.status_code == status.HTTP_404_NOT_FOUND

        m_creator = await client.get(
            f"/api/v1/admin/users/{creator.id}/metrics",
            headers=admin_headers,
        )
        assert m_creator.status_code == status.HTTP_200_OK
        mc = m_creator.json()
        assert mc["user"]["username"] == "fallen_br"
        assert mc["clips_count"] == 3
        assert mc["total_views"] == 230
        assert mc["avg_views_per_clip"] == round(230 / 3, 2)
        assert mc["collections_count"] == 2
        assert mc["reports_made_count"] == 1
        assert mc["reports_received_count"] == 2
        assert mc["reports_received_pending_count"] == 1
        assert mc["last_clip_at"] is not None

        admin_id = admin_test_env["admin"].id
        m_empty = await client.get(
            f"/api/v1/admin/users/{admin_id}/metrics",
            headers=admin_headers,
        )
        assert m_empty.status_code == status.HTTP_200_OK
        me = m_empty.json()
        assert me["clips_count"] == 0
        assert me["avg_views_per_clip"] == 0.0
        assert me["last_clip_at"] is None
        assert me["reports_made_count"] == 0
        assert me["reports_received_count"] == 0
        assert me["reports_received_pending_count"] == 0

        # 4. /reports: 404, 422, direction separation, status filter, pagination
        assert (
            await client.get(
                f"/api/v1/admin/users/{uuid4()}/reports",
                params={"direction": "made"},
                headers=admin_headers,
            )
        ).status_code == status.HTTP_404_NOT_FOUND

        assert (
            await client.get(
                f"/api/v1/admin/users/{creator.id}/reports",
                headers=admin_headers,
            )
        ).status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

        assert (
            await client.get(
                f"/api/v1/admin/users/{creator.id}/reports",
                params={"direction": "invalid"},
                headers=admin_headers,
            )
        ).status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

        assert (
            await client.get(
                f"/api/v1/admin/users/{creator.id}/reports",
                params={"direction": "made", "status": "bogus"},
                headers=admin_headers,
            )
        ).status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

        assert (
            await client.get(
                f"/api/v1/admin/users/{creator.id}/reports",
                params={"direction": "made", "page_size": 51},
                headers=admin_headers,
            )
        ).status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

        received_resp = await client.get(
            f"/api/v1/admin/users/{creator.id}/reports",
            params={"direction": "received", "page": 1, "page_size": 1},
            headers=admin_headers,
        )
        assert received_resp.status_code == status.HTTP_200_OK
        rb = received_resp.json()
        assert rb["total"] == 2
        assert rb["total_pages"] == 2
        assert len(rb["items"]) == 1
        assert rb["items"][0]["id"] == str(r_pending.id)
        assert rb["items"][0]["direction"] == "received"
        assert rb["items"][0]["target_type"] == "clip"
        assert rb["items"][0]["counterpart"]["username"] == "fer_br"

        resolved_only = await client.get(
            f"/api/v1/admin/users/{creator.id}/reports",
            params={"direction": "received", "status": "resolved"},
            headers=admin_headers,
        )
        assert resolved_only.status_code == status.HTTP_200_OK
        assert [item["id"] for item in resolved_only.json()["items"]] == [str(r_resolved.id)]

        made_resp = await client.get(
            f"/api/v1/admin/users/{creator.id}/reports",
            params={"direction": "made"},
            headers=admin_headers,
        )
        assert made_resp.status_code == status.HTTP_200_OK
        mb = made_resp.json()
        assert mb["total"] == 1
        assert mb["items"][0]["id"] == str(r_made.id)
        assert mb["items"][0]["direction"] == "made"
        assert mb["items"][0]["target_title"] == "Clip do Reporter"
        assert mb["items"][0]["counterpart"]["username"] == "fer_br"
