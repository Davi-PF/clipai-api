"""Integration tests for Discord webhooks, privacy isolation, auto-dispatch, and OG sizes."""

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

from app.core.config import Settings
from app.core.database import get_db
from app.core.rate_limit import rate_limiter
from app.core.security import create_access_token
from app.main import create_app
from app.models.clip import Clip, Tag
from app.models.collection import Collection, CollectionClip
from app.models.game import Game
from app.models.user import User
from app.routers.clips import get_storage_service as get_clips_storage_service
from app.services.storage_service import StorageService, StoredObjectMetadata

_VALID_USER_WEBHOOK = "https://discord.com/api/webhooks/111111111111111111/UserToken_123"
_VALID_COLL_WEBHOOK = "https://discordapp.com/api/webhooks/222222222222222222/CollToken_456"


class _WebhookTestStore:
    def __init__(self) -> None:
        self.users: dict[UUID, User] = {}
        self.games: dict[UUID, Game] = {}
        self.clips: dict[UUID, Clip] = {}
        self.collections: dict[UUID, Collection] = {}
        self.collection_clips: dict[tuple[UUID, UUID], CollectionClip] = {}


class _FakeUserRepo:
    def __init__(self, store: _WebhookTestStore, _session: AsyncSession) -> None:
        self._store = store

    async def get_by_id(self, user_id: UUID) -> User | None:
        return self._store.users.get(user_id)

    async def get_by_username(self, username: str) -> User | None:
        normalized = username.strip().lower()
        return next(
            (u for u in self._store.users.values() if u.username.lower() == normalized),
            None,
        )

    async def save(self, user: User) -> User:
        user.updated_at = datetime.now(UTC)
        self._store.users[user.id] = user
        return user

    async def search_users(
        self,
        query: str,
        *,
        exclude_user_id: UUID,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[User], int]:
        needle = query.strip().lstrip("@").lower()
        matches = [
            u
            for u in self._store.users.values()
            if u.id != exclude_user_id and u.is_active and needle in u.username.lower()
        ]
        start = (page - 1) * page_size
        return matches[start : start + page_size], len(matches)

    async def get_public_stats(
        self,
        _user_id: UUID,
        *,
        allowed_collection_privacies: tuple[str, ...] = ("public",),
    ) -> dict[str, int]:
        _ = allowed_collection_privacies
        return {"clips_count": 0, "total_views": 0, "total_likes": 0, "collections_count": 0}


class _FakeFriendshipRepo:
    def __init__(self, _store: _WebhookTestStore, _session: AsyncSession) -> None:
        pass

    async def get_between_users(self, _a: UUID, _b: UUID) -> None:
        return None

    async def get_between_user_and_many(self, _a: UUID, _others: list[UUID]) -> dict[UUID, Any]:
        return {}

    async def are_friends(self, _a: UUID, _b: UUID) -> bool:
        return False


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
    def __init__(self, store: _WebhookTestStore, _session: AsyncSession) -> None:
        self._store = store

    async def get_by_id(self, collection_id: UUID) -> Collection | None:
        return self._store.collections.get(collection_id)

    async def count_by_user(self, user_id: UUID) -> int:
        return sum(1 for c in self._store.collections.values() if c.user_id == user_id)

    async def create(
        self,
        *,
        user_id: UUID,
        title: str,
        description: str | None,
        privacy: str,
        accent_color: str | None,
        show_on_profile: bool = False,
        discord_webhook_url: str | None = None,
    ) -> Collection:
        now = datetime.now(UTC)
        coll = Collection(
            id=uuid4(),
            user_id=user_id,
            title=title,
            description=description,
            privacy=privacy,
            show_on_profile=show_on_profile,
            accent_color=accent_color,
            discord_webhook_url=discord_webhook_url,
            owner=self._store.users[user_id],
            created_at=now,
            updated_at=now,
        )
        self._store.collections[coll.id] = coll
        return coll

    async def list_collections(
        self,
        *,
        mine: bool = False,
        author_username: str | None = None,
        q: str | None = None,
        current_user_id: UUID | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Collection], int]:
        _ = (author_username, q)
        items = list(self._store.collections.values())
        if mine and current_user_id is not None:
            items = [c for c in items if c.user_id == current_user_id]
        else:
            items = [c for c in items if c.privacy == "public"]
        start = (page - 1) * page_size
        return items[start : start + page_size], len(items)

    async def list_profile_collections(
        self,
        *,
        owner_id: UUID,
        allowed_privacies: tuple[str, ...],
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Collection], int]:
        items = [
            c
            for c in self._store.collections.values()
            if c.user_id == owner_id and bool(c.show_on_profile) and c.privacy in allowed_privacies
        ]
        start = (page - 1) * page_size
        return items[start : start + page_size], len(items)

    async def get_collections_preview_metadata(
        self,
        collection_ids: list[UUID],
        *,
        current_user_id: UUID | None,
    ) -> dict[UUID, tuple[int, list[str]]]:
        _ = current_user_id
        return {cid: (0, []) for cid in collection_ids}

    async def list_collection_clips(
        self,
        _collection_id: UUID,
        *,
        current_user_id: UUID | None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[CollectionClip], int]:
        _ = (current_user_id, page, page_size)
        return [], 0

    async def get_clip_link(self, collection_id: UUID, clip_id: UUID) -> CollectionClip | None:
        return self._store.collection_clips.get((collection_id, clip_id))

    async def get_next_position(self, collection_id: UUID) -> int:
        positions = [
            link.position
            for (cid, _), link in self._store.collection_clips.items()
            if cid == collection_id
        ]
        return max(positions) + 1 if positions else 0

    async def add_clip(
        self,
        *,
        collection_id: UUID,
        clip_id: UUID,
        position: int,
    ) -> CollectionClip:
        link = CollectionClip(
            collection_id=collection_id,
            clip_id=clip_id,
            position=position,
            added_at=datetime.now(UTC),
            clip=self._store.clips[clip_id],
        )
        self._store.collection_clips[(collection_id, clip_id)] = link
        return link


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


@pytest.fixture
def webhook_env(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    """Provide isolated ASGI app with fake repositories and mocked R2 storage."""
    store = _WebhookTestStore()
    owner = _make_user("fallen_br")
    other = _make_user("fer_br")
    game = Game(id=uuid4(), name="Counter-Strike 2", slug="cs2")
    store.users[owner.id] = owner
    store.users[other.id] = other
    store.games[game.id] = game

    monkeypatch.setattr("app.core.dependencies.UserRepository", lambda s: _FakeUserRepo(store, s))
    monkeypatch.setattr(
        "app.services.user_service.UserRepository", lambda s: _FakeUserRepo(store, s)
    )
    monkeypatch.setattr(
        "app.services.user_service.FriendshipRepository",
        lambda s: _FakeFriendshipRepo(store, s),
    )
    monkeypatch.setattr(
        "app.services.collection_service.UserRepository", lambda s: _FakeUserRepo(store, s)
    )
    monkeypatch.setattr(
        "app.services.collection_service.CollectionRepository",
        lambda s: _FakeCollectionRepo(store, s),
    )
    monkeypatch.setattr(
        "app.services.collection_service.ClipRepository", lambda s: _FakeClipRepo(store, s)
    )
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

    application = create_app(settings=test_settings)
    db_session = AsyncMock(spec=AsyncSession)

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    application.dependency_overrides[get_db] = _override_get_db
    application.dependency_overrides[get_clips_storage_service] = lambda: storage_mock

    return {
        "app": application,
        "store": store,
        "owner": owner,
        "other": other,
        "game": game,
        "owner_headers": {
            "Authorization": f"Bearer {create_access_token(owner.id, test_settings)}"
        },
        "other_headers": {
            "Authorization": f"Bearer {create_access_token(other.id, test_settings)}"
        },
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


async def test_user_webhook_configuration_privacy_and_ssrf_validation(
    webhook_env: dict[str, Any],
) -> None:
    """Save/clear user webhook, reject SSRF URLs, and hide webhook from non-owner endpoints."""
    app = webhook_env["app"]
    owner_headers = webhook_env["owner_headers"]
    other_headers = webhook_env["other_headers"]

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # Reject SSRF/non-Discord URL
        bad = await client.patch(
            "/api/v1/users/me",
            headers=owner_headers,
            json={"discord_webhook_url": "http://127.0.0.1:8080/internal"},
        )
        assert bad.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        assert bad.json()["error"]["code"] == "VALIDATION_ERROR"

        # Save valid Discord webhook
        saved = await client.patch(
            "/api/v1/users/me",
            headers=owner_headers,
            json={"discord_webhook_url": _VALID_USER_WEBHOOK},
        )
        assert saved.status_code == status.HTTP_200_OK
        assert saved.json()["discord_webhook_url"] == _VALID_USER_WEBHOOK

        # Visible in /auth/me and /users/me
        me_auth = await client.get("/api/v1/auth/me", headers=owner_headers)
        assert me_auth.status_code == status.HTTP_200_OK
        assert me_auth.json()["discord_webhook_url"] == _VALID_USER_WEBHOOK

        # NEVER exposed in public profile or user search
        pub_self = await client.get("/api/v1/users/fallen_br", headers=owner_headers)
        assert pub_self.status_code == status.HTTP_200_OK
        assert "discord_webhook_url" not in pub_self.json()

        pub_other = await client.get("/api/v1/users/fallen_br", headers=other_headers)
        assert "discord_webhook_url" not in pub_other.json()

        search_resp = await client.get("/api/v1/users/search?q=fallen", headers=other_headers)
        assert search_resp.status_code == status.HTTP_200_OK
        assert "discord_webhook_url" not in search_resp.json()["items"][0]

        # Clear with empty string -> normalized to None
        cleared = await client.patch(
            "/api/v1/users/me",
            headers=owner_headers,
            json={"discord_webhook_url": ""},
        )
        assert cleared.status_code == status.HTTP_200_OK
        assert cleared.json()["discord_webhook_url"] is None


async def test_user_webhook_test_endpoint_flows_and_rate_limit(
    webhook_env: dict[str, Any],
) -> None:
    """Cover explicit/saved URL test ping, Discord errors, and rate limiting."""
    app = webhook_env["app"]
    owner: User = webhook_env["owner"]
    owner_headers = webhook_env["owner_headers"]

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # Missing URL when user has none saved
        no_url = await client.post("/api/v1/users/me/webhook/test", headers=owner_headers)
        assert no_url.status_code == status.HTTP_400_BAD_REQUEST
        assert no_url.json()["error"]["code"] == "BAD_REQUEST"

        # Invalid URL in payload -> 422
        bad_url = await client.post(
            "/api/v1/users/me/webhook/test",
            headers=owner_headers,
            json={"webhook_url": "https://evil.com/api/webhooks/1/a"},
        )
        assert bad_url.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

        # Explicit valid URL -> 200 OK
        patcher_ok, calls_ok = _patch_discord_http(status_code=204)
        with patcher_ok:
            ok_explicit = await client.post(
                "/api/v1/users/me/webhook/test",
                headers=owner_headers,
                json={"webhook_url": _VALID_USER_WEBHOOK},
            )
        assert ok_explicit.status_code == status.HTTP_200_OK
        assert ok_explicit.json()["ok"] is True
        assert len(calls_ok) == 1
        assert "embeds" not in calls_ok[0]["json"]

        # Saved URL used when body is omitted
        owner.discord_webhook_url = _VALID_USER_WEBHOOK
        patcher_saved, calls_saved = _patch_discord_http(status_code=204)
        with patcher_saved:
            ok_saved = await client.post("/api/v1/users/me/webhook/test", headers=owner_headers)
        assert ok_saved.status_code == status.HTTP_200_OK
        assert len(calls_saved) == 1

        # Discord 404 -> 400 DISCORD_WEBHOOK_FAILED
        patcher_404, _ = _patch_discord_http(status_code=404)
        with patcher_404:
            err_404 = await client.post("/api/v1/users/me/webhook/test", headers=owner_headers)
        assert err_404.status_code == status.HTTP_400_BAD_REQUEST
        assert err_404.json()["error"]["code"] == "DISCORD_WEBHOOK_FAILED"

        # Discord timeout -> 502 DISCORD_WEBHOOK_FAILED
        patcher_timeout, _ = _patch_discord_http(side_effect=httpx.TimeoutException("timeout"))
        with patcher_timeout:
            err_timeout = await client.post("/api/v1/users/me/webhook/test", headers=owner_headers)
        assert err_timeout.status_code == status.HTTP_502_BAD_GATEWAY
        assert err_timeout.json()["error"]["code"] == "DISCORD_WEBHOOK_FAILED"

        # Rate limit: 5 requests/minute pass, 6th request returns 429
        rate_limiter.reset()
        patcher_ok2, _ = _patch_discord_http(status_code=204)
        with patcher_ok2:
            for _ in range(5):
                allowed = await client.post("/api/v1/users/me/webhook/test", headers=owner_headers)
                assert allowed.status_code == status.HTTP_200_OK
            sixth = await client.post("/api/v1/users/me/webhook/test", headers=owner_headers)
        assert sixth.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert sixth.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"


async def test_collection_webhook_privacy_and_auto_dispatch(
    webhook_env: dict[str, Any],
) -> None:
    """Isolate collection webhook to owner only and dispatch on adding ready public clips."""
    app = webhook_env["app"]
    store: _WebhookTestStore = webhook_env["store"]
    owner: User = webhook_env["owner"]
    game: Game = webhook_env["game"]
    owner_headers = webhook_env["owner_headers"]
    other_headers = webhook_env["other_headers"]

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # Create collection with webhook
        created = await client.post(
            "/api/v1/collections",
            headers=owner_headers,
            json={
                "title": "Clutches Mirage",
                "privacy": "public",
                "show_on_profile": True,
                "discord_webhook_url": _VALID_COLL_WEBHOOK,
            },
        )
        assert created.status_code == status.HTTP_201_CREATED
        coll_id = created.json()["id"]
        assert created.json()["discord_webhook_url"] == _VALID_COLL_WEBHOOK

        # Owner sees webhook in mine, detail, and profile showcase
        mine_list = await client.get("/api/v1/collections?mine=true", headers=owner_headers)
        assert mine_list.json()["items"][0]["discord_webhook_url"] == _VALID_COLL_WEBHOOK
        owner_detail = await client.get(f"/api/v1/collections/{coll_id}", headers=owner_headers)
        assert owner_detail.json()["discord_webhook_url"] == _VALID_COLL_WEBHOOK

        # Anonymous and third parties NEVER see collection webhook
        anon_list = await client.get("/api/v1/collections")
        assert anon_list.json()["items"][0]["discord_webhook_url"] is None
        anon_detail = await client.get(f"/api/v1/collections/{coll_id}")
        assert anon_detail.json()["discord_webhook_url"] is None
        other_profile_colls = await client.get(
            "/api/v1/users/fallen_br/collections",
            headers=other_headers,
        )
        assert other_profile_colls.json()["items"][0]["discord_webhook_url"] is None

        # Create public and unlisted ready clips
        now = datetime.now(UTC)
        public_clip = Clip(
            id=uuid4(),
            slug="pubclip01",
            user_id=owner.id,
            game_id=game.id,
            title="Public Ace",
            status="ready",
            privacy="public",
            video_object_key=f"clips/{owner.id}/pub/video.mp4",
            thumbnail_object_key=None,
            file_size_bytes=5_000_000,
            duration_seconds=Decimal("20.00"),
            mime_type="video/mp4",
            technical_metadata={"width": 1920, "height": 1080},
            author=owner,
            game=game,
            tags=[],
            created_at=now,
            updated_at=now,
        )
        unlisted_clip = Clip(
            id=uuid4(),
            slug="unlclip01",
            user_id=owner.id,
            game_id=game.id,
            title="Unlisted Ace",
            status="ready",
            privacy="unlisted",
            video_object_key=f"clips/{owner.id}/unl/video.mp4",
            thumbnail_object_key=None,
            file_size_bytes=5_000_000,
            duration_seconds=Decimal("20.00"),
            mime_type="video/mp4",
            technical_metadata={"width": 1920, "height": 1080},
            author=owner,
            game=game,
            tags=[],
            created_at=now,
            updated_at=now,
        )
        store.clips[public_clip.id] = public_clip
        store.clips[unlisted_clip.id] = unlisted_clip

        # Adding public clip triggers collection webhook (no embeds)
        patcher_ok, calls_ok = _patch_discord_http(status_code=204)
        with patcher_ok:
            add_pub = await client.post(
                f"/api/v1/collections/{coll_id}/clips",
                headers=owner_headers,
                json={"clip_id": str(public_clip.id)},
            )
            # Re-adding same clip (idempotent) must NOT fire webhook again
            add_pub_again = await client.post(
                f"/api/v1/collections/{coll_id}/clips",
                headers=owner_headers,
                json={"clip_id": str(public_clip.id), "position": 0},
            )
            # Adding unlisted clip must NOT fire webhook
            add_unl = await client.post(
                f"/api/v1/collections/{coll_id}/clips",
                headers=owner_headers,
                json={"clip_id": str(unlisted_clip.id)},
            )

        assert add_pub.status_code == status.HTTP_201_CREATED
        assert add_pub_again.status_code == status.HTTP_201_CREATED
        assert add_unl.status_code == status.HTTP_201_CREATED
        assert len(calls_ok) == 1
        assert calls_ok[0]["url"] == _VALID_COLL_WEBHOOK
        assert "embeds" not in calls_ok[0]["json"]
        assert "/c/pubclip01" in calls_ok[0]["json"]["content"]

        # PATCH collection can clear webhook URL
        cleared = await client.patch(
            f"/api/v1/collections/{coll_id}",
            headers=owner_headers,
            json={"discord_webhook_url": ""},
        )
        assert cleared.status_code == status.HTTP_200_OK
        assert cleared.json()["discord_webhook_url"] is None


async def test_clip_confirm_webhook_triggers_and_public_video_dimensions(
    webhook_env: dict[str, Any],
) -> None:
    """Trigger webhook only on public clip confirm and expose OG width/height publicly."""
    app = webhook_env["app"]
    owner: User = webhook_env["owner"]
    game: Game = webhook_env["game"]
    owner.discord_webhook_url = _VALID_USER_WEBHOOK
    owner_headers = webhook_env["owner_headers"]

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # 1. Public vertical clip (1080x1920)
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
        assert calls_pub[0]["url"] == _VALID_USER_WEBHOOK
        assert "embeds" not in calls_pub[0]["json"]
        assert (
            calls_pub[0]["json"]["content"]
            == f"🎬 **FALLEN_BR** publicou um novo clipe de **Counter-Strike 2**: http://localhost:3000/c/{pub_slug}"
        )

        # 2. Friends & unlisted clips must NOT trigger webhook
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

        # 3. Discord failure during confirm background task must NOT fail confirm endpoint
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

        # 4. GET /api/v1/clips/{slug} exposes video_width/height publicly, hiding technical_metadata
        anon_detail = await client.get(f"/api/v1/clips/{pub_slug}")
        assert anon_detail.status_code == status.HTTP_200_OK
        anon_data = anon_detail.json()
        assert anon_data["video_width"] == 1080
        assert anon_data["video_height"] == 1920
        assert anon_data["technical_metadata"] is None
        assert anon_data["file_size_bytes"] is None

        owner_detail = await client.get(f"/api/v1/clips/{pub_slug}", headers=owner_headers)
        assert owner_detail.status_code == status.HTTP_200_OK
        owner_data = owner_detail.json()
        assert owner_data["video_width"] == 1080
        assert owner_data["video_height"] == 1920
        assert owner_data["technical_metadata"]["width"] == 1080
        assert owner_data["file_size_bytes"] == 10_485_760
