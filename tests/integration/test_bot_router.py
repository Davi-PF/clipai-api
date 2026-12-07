"""Integration tests for /api/v1/bot/* endpoints."""

import secrets
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import status
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import get_db
from app.main import create_app
from app.models.clip import Clip, Tag
from app.models.game import Game
from app.models.user import User
from app.routers.bot import get_storage_service as get_bot_storage_service
from app.services.storage_service import StorageService


class _InMemoryBotStore:
    """In-memory backing store for users, clips, and watch sessions."""

    def __init__(self) -> None:
        self.users: dict[UUID, User] = {}
        self.clips: dict[UUID, Clip] = {}
        self.watch_sessions: list[tuple[UUID, UUID, datetime]] = []


class _FakeBotUserRepo:
    def __init__(self, store: _InMemoryBotStore, _session: AsyncSession) -> None:
        self._store = store

    async def get_by_discord_id(self, discord_id: str) -> User | None:
        cleaned = discord_id.strip()
        return next(
            (u for u in self._store.users.values() if u.discord_id == cleaned),
            None,
        )


class _FakeBotTelemetryRepo:
    def __init__(self, store: _InMemoryBotStore, _session: AsyncSession) -> None:
        self._store = store

    async def list_recent_viewed_clips_by_viewer(
        self,
        viewer_id: UUID,
        *,
        limit: int = 10,
    ) -> list[tuple[Clip, datetime]]:
        latest_by_clip: dict[UUID, datetime] = {}
        for clip_id, session_viewer_id, updated_at in self._store.watch_sessions:
            if session_viewer_id != viewer_id:
                continue
            prev = latest_by_clip.get(clip_id)
            if prev is None or updated_at > prev:
                latest_by_clip[clip_id] = updated_at

        rows: list[tuple[Clip, datetime]] = []
        for clip_id, watched_at in latest_by_clip.items():
            clip = self._store.clips.get(clip_id)
            if clip is None or clip.status != "ready":
                continue
            if clip.privacy in ("public", "unlisted") or clip.user_id == viewer_id:
                rows.append((clip, watched_at))

        rows.sort(key=lambda item: (item[1], item[0].id), reverse=True)
        return rows[:limit]


def _build_bot_app(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
    *,
    bot_api_key: str,
) -> dict[str, Any]:
    store = _InMemoryBotStore()
    now = datetime.now(UTC)

    user = User(
        id=uuid4(),
        username="fallen_br",
        email="fallen@clipai.com.br",
        password_hash="hashed",
        display_name="FalleN",
        avatar_source="none",
        discord_id="112233445566778899",
        discord_username="fallen_disc",
        is_email_verified=True,
        is_active=True,
        is_2fa_enabled=False,
        created_at=now,
        updated_at=now,
    )
    store.users[user.id] = user

    monkeypatch.setattr(
        "app.services.bot_service.UserRepository",
        lambda s: _FakeBotUserRepo(store, s),
    )
    monkeypatch.setattr(
        "app.services.bot_service.TelemetryRepository",
        lambda s: _FakeBotTelemetryRepo(store, s),
    )

    storage_mock = MagicMock(spec=StorageService)
    storage_mock.build_public_url.side_effect = lambda key: f"https://cdn.clipai.test/{key}"

    configured_settings = test_settings.model_copy(update={"bot_api_key": SecretStr(bot_api_key)})
    application = create_app(settings=configured_settings)
    db_session = AsyncMock(spec=AsyncSession)

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    application.dependency_overrides[get_db] = _override_get_db
    application.dependency_overrides[get_bot_storage_service] = lambda: storage_mock
    from app.core.config import get_settings

    application.dependency_overrides[get_settings] = lambda: configured_settings

    return {"app": application, "store": store, "user": user, "api_key": bot_api_key}


def _seed_clip(
    store: _InMemoryBotStore,
    owner: User,
    *,
    slug: str,
    title: str,
    status_val: str = "ready",
) -> Clip:
    now = datetime.now(UTC)
    clip_id = uuid4()
    clip = Clip(
        id=clip_id,
        slug=slug,
        user_id=owner.id,
        game_id=None,
        title=title,
        description=None,
        status=status_val,
        privacy="public",
        video_object_key=f"clips/{owner.id}/{clip_id}/video.mp4",
        thumbnail_object_key=f"clips/{owner.id}/{clip_id}/thumb.webp",
        file_size_bytes=2_000_000,
        duration_seconds=Decimal("25.00"),
        mime_type="video/mp4",
        technical_metadata={},
        views_count=15,
        likes_count=3,
        favorites_count=1,
        author=owner,
        game=Game(id=uuid4(), name="CS2", slug="cs2"),
        tags=[Tag(id=uuid4(), name="ace", slug="ace")],
        created_at=now,
        updated_at=now,
    )
    store.clips[clip_id] = clip
    return clip


async def test_bot_recent_views_rejects_unconfigured_missing_or_invalid_key(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Reject /api/v1/bot/* when BOT_API_KEY is unset (403) or header is invalid (401)."""
    unconfigured = _build_bot_app(test_settings, monkeypatch, bot_api_key="")
    async with AsyncClient(
        transport=ASGITransport(app=unconfigured["app"]),
        base_url="http://testserver",
    ) as client:
        resp = await client.get(
            "/api/v1/bot/users/112233445566778899/recent-views",
            headers={"X-Bot-Api-Key": secrets.token_hex(8)},
        )
        assert resp.status_code == status.HTTP_403_FORBIDDEN
        assert resp.json()["error"]["code"] == "FORBIDDEN"

    api_key = secrets.token_hex(16)
    configured = _build_bot_app(test_settings, monkeypatch, bot_api_key=api_key)
    async with AsyncClient(
        transport=ASGITransport(app=configured["app"]),
        base_url="http://testserver",
    ) as client:
        missing_hdr = await client.get("/api/v1/bot/users/112233445566778899/recent-views")
        assert missing_hdr.status_code == status.HTTP_401_UNAUTHORIZED
        assert missing_hdr.json()["error"]["code"] == "INVALID_TOKEN"

        wrong_hdr = await client.get(
            "/api/v1/bot/users/112233445566778899/recent-views",
            headers={"X-Bot-Api-Key": secrets.token_hex(16)},
        )
        assert wrong_hdr.status_code == status.HTTP_401_UNAUTHORIZED
        assert wrong_hdr.json()["error"]["code"] == "INVALID_TOKEN"


async def test_bot_recent_views_returns_distinct_ready_clips_and_404_for_unlinked_user(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Return distinct ready clips ordered by watch timestamp or 404 when unlinked."""
    api_key = secrets.token_hex(16)
    env = _build_bot_app(test_settings, monkeypatch, bot_api_key=api_key)
    store: _InMemoryBotStore = env["store"]
    user: User = env["user"]
    headers = {"X-Bot-Api-Key": api_key}
    now = datetime.now(UTC)

    async with AsyncClient(
        transport=ASGITransport(app=env["app"]),
        base_url="http://testserver",
    ) as client:
        unlinked = await client.get("/api/v1/bot/users/999999999/recent-views", headers=headers)
        assert unlinked.status_code == status.HTTP_404_NOT_FOUND
        assert unlinked.json()["error"]["code"] == "RESOURCE_NOT_FOUND"
        assert "discord" in unlinked.json()["error"]["message"].lower()

        empty_resp = await client.get(
            f"/api/v1/bot/users/{user.discord_id}/recent-views",
            headers=headers,
        )
        assert empty_resp.status_code == status.HTTP_200_OK
        assert empty_resp.json()["items"] == []
        assert empty_resp.json()["total"] == 0

        clip_old = _seed_clip(store, user, slug="clip-old", title="Clipe Antigo")
        clip_mid = _seed_clip(store, user, slug="clip-mid", title="Clipe Medio")
        clip_new = _seed_clip(store, user, slug="clip-new", title="Clipe Recente")
        clip_pending = _seed_clip(
            store,
            user,
            slug="clip-pending",
            title="Clipe Pendente",
            status_val="pending_upload",
        )

        # Duplicate sessions for clip_old (older + newest rewatch) and pending clip
        store.watch_sessions.extend(
            [
                (clip_old.id, user.id, now - timedelta(hours=5)),
                (clip_mid.id, user.id, now - timedelta(hours=3)),
                (clip_new.id, user.id, now - timedelta(hours=2)),
                (clip_old.id, user.id, now - timedelta(minutes=10)),
                (clip_pending.id, user.id, now - timedelta(minutes=1)),
            ]
        )

        full_resp = await client.get(
            f"/api/v1/bot/users/{user.discord_id}/recent-views",
            headers=headers,
        )
        assert full_resp.status_code == status.HTTP_200_OK
        payload = full_resp.json()
        assert payload["total"] == 3
        assert [item["slug"] for item in payload["items"]] == [
            "clip-old",
            "clip-new",
            "clip-mid",
        ]

        limited_resp = await client.get(
            f"/api/v1/bot/users/{user.discord_id}/recent-views",
            params={"limit": 2},
            headers=headers,
        )
        assert limited_resp.status_code == status.HTTP_200_OK
        assert [item["slug"] for item in limited_resp.json()["items"]] == [
            "clip-old",
            "clip-new",
        ]

        invalid_limit = await client.get(
            f"/api/v1/bot/users/{user.discord_id}/recent-views",
            params={"limit": 11},
            headers=headers,
        )
        assert invalid_limit.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
