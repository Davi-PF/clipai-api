"""Integration tests for global Discord webhook dispatch on confirm and OG clip dimensions."""

from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import status
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.core.security import create_access_token
from app.main import create_app
from app.models.clip import Clip, Tag
from app.models.game import Game
from app.models.user import User
from app.routers.clips import get_storage_service as get_clips_storage_service
from app.services.storage_service import StorageService, StoredObjectMetadata

_GLOBAL_WEBHOOK_URL = "https://discord.com/api/webhooks/111111111111111111/GlobalToken_123"


class _WebhookTestStore:
    def __init__(self) -> None:
        self.users: dict[UUID, User] = {}
        self.games: dict[UUID, Game] = {}
        self.clips: dict[UUID, Clip] = {}


class _FakeUserRepo:
    def __init__(self, store: _WebhookTestStore, _session: AsyncSession) -> None:
        self._store = store

    async def get_by_id(self, user_id: UUID) -> User | None:
        return self._store.users.get(user_id)


class _FakeGameRepo:
    def __init__(self, store: _WebhookTestStore, _session: AsyncSession) -> None:
        self._store = store

    async def get_by_id(self, game_id: UUID) -> Game | None:
        return self._store.games.get(game_id)


class _FakeTagRepo:
    async def get_or_create_many(self, _raw_tags: list[str]) -> list[Tag]:
        return []


class _FakeClipRepo:
    def __init__(self, store: _WebhookTestStore, _session: AsyncSession) -> None:
        self._store = store

    async def get_by_id(self, clip_id: UUID, *, load_relations: bool = True) -> Clip | None:
        _ = load_relations
        return self._store.clips.get(clip_id)

    async def get_by_slug(self, slug: str) -> Clip | None:
        return next((c for c in self._store.clips.values() if c.slug == slug), None)

    async def get_by_identifier(self, identifier: str) -> Clip | None:
        try:
            return self._store.clips.get(UUID(identifier))
        except ValueError:
            return await self.get_by_slug(identifier)

    async def count_pending_by_user(self, user_id: UUID) -> int:
        return sum(
            1
            for c in self._store.clips.values()
            if c.user_id == user_id and c.status == "pending_upload"
        )

    async def create(
        self,
        *,
        clip_id: UUID,
        slug: str,
        user_id: UUID,
        game_id: UUID | None,
        title: str,
        description: str | None,
        privacy: str,
        video_object_key: str,
        thumbnail_object_key: str | None,
        file_size_bytes: int,
        duration_seconds: Decimal,
        mime_type: str,
        technical_metadata: dict[str, Any],
        tags: list[Tag],
    ) -> Clip:
        now = datetime.now(UTC)
        clip = Clip(
            id=clip_id,
            slug=slug,
            user_id=user_id,
            game_id=game_id,
            title=title,
            description=description,
            status="pending_upload",
            privacy=privacy,
            video_object_key=video_object_key,
            thumbnail_object_key=thumbnail_object_key,
            file_size_bytes=file_size_bytes,
            duration_seconds=duration_seconds,
            mime_type=mime_type,
            technical_metadata=technical_metadata,
            views_count=0,
            likes_count=0,
            favorites_count=0,
            author=self._store.users[user_id],
            game=self._store.games.get(game_id) if game_id else None,
            tags=list(tags),
            created_at=now,
            updated_at=now,
        )
        self._store.clips[clip.id] = clip
        return clip

    async def get_user_interaction_clip_ids(
        self,
        _user_id: UUID,
        _clip_ids: list[UUID],
    ) -> tuple[set[UUID], set[UUID]]:
        return set(), set()


class _FakeCollectionRepo:
    def __init__(self, _store: _WebhookTestStore, _session: AsyncSession) -> None:
        pass


def _make_user(username: str) -> User:
    now = datetime.now(UTC)
    return User(
        id=uuid4(),
        username=username,
        email=f"{username}@clipai.com.br",
        password_hash="hashed",
        display_name=username.upper(),
        avatar_source="none",
        collections_visibility="public",
        is_email_verified=True,
        is_active=True,
        is_2fa_enabled=False,
        created_at=now,
        updated_at=now,
    )


def _build_env(
    *,
    settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    store = _WebhookTestStore()
    owner = _make_user("fallen_br")
    game = Game(id=uuid4(), name="Counter-Strike 2", slug="cs2")
    store.users[owner.id] = owner
    store.games[game.id] = game

    monkeypatch.setattr("app.core.dependencies.UserRepository", lambda s: _FakeUserRepo(store, s))
    monkeypatch.setattr(
        "app.services.clip_service.ClipRepository", lambda s: _FakeClipRepo(store, s)
    )
    monkeypatch.setattr(
        "app.services.clip_service.CollectionRepository",
        lambda s: _FakeCollectionRepo(store, s),
    )
    monkeypatch.setattr(
        "app.services.clip_service.GameRepository", lambda s: _FakeGameRepo(store, s)
    )
    monkeypatch.setattr("app.services.clip_service.TagRepository", lambda _s: _FakeTagRepo())

    storage_mock = MagicMock(spec=StorageService)
    storage_mock.build_video_key.side_effect = StorageService.build_video_key
    storage_mock.build_thumbnail_key.side_effect = StorageService.build_thumbnail_key
    storage_mock.build_public_url.side_effect = lambda key: f"https://cdn.clipai.test/{key}"
    storage_mock.generate_presigned_upload_url = AsyncMock(return_value="https://r2.test/put")
    storage_mock.verify_object_exists = AsyncMock(
        return_value=StoredObjectMetadata(content_length=10_485_760, content_type="video/mp4")
    )
    storage_mock.delete_objects = AsyncMock()

    application = create_app(settings=settings)
    db_session = AsyncMock(spec=AsyncSession)

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    application.dependency_overrides[get_db] = _override_get_db
    application.dependency_overrides[get_settings] = lambda: settings
    application.dependency_overrides[get_clips_storage_service] = lambda: storage_mock

    return {
        "app": application,
        "store": store,
        "owner": owner,
        "game": game,
        "owner_headers": {"Authorization": f"Bearer {create_access_token(owner.id, settings)}"},
    }


def _patch_discord_http(
    *,
    status_code: int = 204,
    side_effect: Exception | None = None,
) -> tuple[Any, list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []
    client_instance = AsyncMock()

    async def _post(url: str, *, json: dict[str, Any]) -> httpx.Response:
        calls.append({"url": url, "json": json})
        if side_effect is not None:
            raise side_effect
        return httpx.Response(status_code=status_code, request=httpx.Request("POST", url))

    client_instance.post = AsyncMock(side_effect=_post)
    cm = AsyncMock()
    cm.__aenter__.return_value = client_instance
    cm.__aexit__.return_value = None
    return patch("app.services.discord_webhook_service.httpx.AsyncClient", return_value=cm), calls


async def test_global_webhook_triggers_on_public_confirm_and_exposes_og_dimensions(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Dispatch global Discord webhook for public clips and expose OG dimensions publicly."""
    configured_settings = test_settings.model_copy(
        update={"discord_clips_webhook_url": _GLOBAL_WEBHOOK_URL}
    )
    env = _build_env(settings=configured_settings, monkeypatch=monkeypatch)
    app = env["app"]
    game: Game = env["game"]
    owner_headers = env["owner_headers"]

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # Profile responses no longer carry per-user discord_webhook_url
        me_resp = await client.get("/api/v1/auth/me", headers=owner_headers)
        assert me_resp.status_code == status.HTTP_200_OK
        assert "discord_webhook_url" not in me_resp.json()

        # 1. Public vertical clip (1080x1920) with game
        up_pub = await client.post(
            "/api/v1/clips/upload-url",
            headers=owner_headers,
            json={
                "title": "Vertical Clutch",
                "game_id": str(game.id),
                "privacy": "public",
                "video_mime_type": "video/mp4",
                "video_size_bytes": 10_485_760,
                "duration_seconds": 25.0,
                "technical_metadata": {
                    "codec": "h264",
                    "container": "mp4",
                    "width": 1080,
                    "height": 1920,
                    "resolution_label": "1080p",
                    "fps": 60,
                    "bitrate_kbps": 8000,
                },
            },
        )
        assert up_pub.status_code == status.HTTP_201_CREATED
        pub_id = up_pub.json()["clip_id"]
        pub_slug = up_pub.json()["slug"]

        patcher_pub, calls_pub = _patch_discord_http(status_code=204)
        with patcher_pub:
            conf_pub = await client.post(
                f"/api/v1/clips/{pub_id}/confirm",
                headers=owner_headers,
            )
        assert conf_pub.status_code == status.HTTP_200_OK
        assert len(calls_pub) == 1
        assert calls_pub[0]["url"] == _GLOBAL_WEBHOOK_URL
        assert "embeds" not in calls_pub[0]["json"]
        assert calls_pub[0]["json"] == {
            "username": "CLIPAÍ",
            "content": (
                "🎬 **FALLEN_BR** publicou um novo clipe de **Counter-Strike 2**: "
                f"http://localhost:3000/c/{pub_slug}"
            ),
        }

        # 2. Public horizontal clip (1920x1080) without game
        up_horiz = await client.post(
            "/api/v1/clips/upload-url",
            headers=owner_headers,
            json={
                "title": "Horizontal Clutch",
                "privacy": "public",
                "video_mime_type": "video/mp4",
                "video_size_bytes": 10_485_760,
                "duration_seconds": 20.0,
                "technical_metadata": {
                    "codec": "h264",
                    "container": "mp4",
                    "width": 1920,
                    "height": 1080,
                    "resolution_label": "1080p",
                    "fps": 60,
                    "bitrate_kbps": 9000,
                },
            },
        )
        horiz_id = up_horiz.json()["clip_id"]
        horiz_slug = up_horiz.json()["slug"]

        patcher_horiz, calls_horiz = _patch_discord_http(status_code=204)
        with patcher_horiz:
            conf_horiz = await client.post(
                f"/api/v1/clips/{horiz_id}/confirm-upload",
                headers=owner_headers,
            )
        assert conf_horiz.status_code == status.HTTP_200_OK
        assert len(calls_horiz) == 1
        assert calls_horiz[0]["json"] == {
            "username": "CLIPAÍ",
            "content": f"🎬 **FALLEN_BR** publicou um novo clipe: http://localhost:3000/c/{horiz_slug}",
        }

        # 3. Friends & unlisted clips must NOT trigger global webhook
        for hidden_privacy in ("friends", "unlisted"):
            up_hid = await client.post(
                "/api/v1/clips/upload-url",
                headers=owner_headers,
                json={
                    "title": f"Clip {hidden_privacy}",
                    "privacy": hidden_privacy,
                    "video_mime_type": "video/mp4",
                    "video_size_bytes": 10_485_760,
                    "duration_seconds": 15.0,
                },
            )
            hid_id = up_hid.json()["clip_id"]
            patcher_hid, calls_hid = _patch_discord_http(status_code=204)
            with patcher_hid:
                conf_hid = await client.post(
                    f"/api/v1/clips/{hid_id}/confirm-upload",
                    headers=owner_headers,
                )
            assert conf_hid.status_code == status.HTTP_200_OK
            assert calls_hid == []

        # 4. Discord timeout during confirm background task must NOT fail confirm endpoint
        up_err = await client.post(
            "/api/v1/clips/upload-url",
            headers=owner_headers,
            json={
                "title": "Public com erro Discord",
                "privacy": "public",
                "video_mime_type": "video/mp4",
                "video_size_bytes": 10_485_760,
                "duration_seconds": 18.0,
            },
        )
        patcher_timeout, _ = _patch_discord_http(side_effect=httpx.TimeoutException("timeout"))
        with patcher_timeout:
            conf_err = await client.post(
                f"/api/v1/clips/{up_err.json()['clip_id']}/confirm-upload",
                headers=owner_headers,
            )
        assert conf_err.status_code == status.HTTP_200_OK

        # 5. GET /api/v1/clips/{slug} exposes video_width/height publicly, hiding technical_metadata
        for slug, expected_w, expected_h in (
            (pub_slug, 1080, 1920),
            (horiz_slug, 1920, 1080),
        ):
            anon_detail = await client.get(f"/api/v1/clips/{slug}")
            assert anon_detail.status_code == status.HTTP_200_OK
            anon_data = anon_detail.json()
            assert anon_data["video_width"] == expected_w
            assert anon_data["video_height"] == expected_h
            assert anon_data["technical_metadata"] is None
            assert anon_data["file_size_bytes"] is None

        owner_detail = await client.get(f"/api/v1/clips/{pub_slug}", headers=owner_headers)
        assert owner_detail.status_code == status.HTTP_200_OK
        owner_data = owner_detail.json()
        assert owner_data["video_width"] == 1080
        assert owner_data["video_height"] == 1920
        assert owner_data["technical_metadata"]["width"] == 1080
        assert owner_data["file_size_bytes"] == 10_485_760


async def test_global_webhook_does_not_dispatch_when_env_var_empty(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Confirming a public clip makes no Discord call when DISCORD_CLIPS_WEBHOOK_URL is empty."""
    unconfigured_settings = test_settings.model_copy(update={"discord_clips_webhook_url": ""})
    env = _build_env(settings=unconfigured_settings, monkeypatch=monkeypatch)
    app = env["app"]
    owner_headers = env["owner_headers"]

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        up_pub = await client.post(
            "/api/v1/clips/upload-url",
            headers=owner_headers,
            json={
                "title": "Public Sem Webhook",
                "privacy": "public",
                "video_mime_type": "video/mp4",
                "video_size_bytes": 10_485_760,
                "duration_seconds": 20.0,
            },
        )
        assert up_pub.status_code == status.HTTP_201_CREATED

        patcher, calls = _patch_discord_http(status_code=204)
        with patcher:
            conf = await client.post(
                f"/api/v1/clips/{up_pub.json()['clip_id']}/confirm",
                headers=owner_headers,
            )
        assert conf.status_code == status.HTTP_200_OK
        assert calls == []
