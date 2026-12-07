"""End-to-end integration tests for /api/v1/games, /api/v1/tags, and /api/v1/clips/*."""

from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import UUID, uuid4

import pytest
from fastapi import status
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import get_db
from app.core.security import create_access_token
from app.main import create_app
from app.models.clip import Clip, Tag
from app.models.friendship import Friendship
from app.models.game import Game
from app.models.user import User
from app.repositories.tag_repository import normalize_tag_slug
from app.routers.clips import get_storage_service as get_clips_storage_service
from app.routers.games import get_storage_service as get_games_storage_service
from app.services.storage_service import StorageService, StoredObjectMetadata


class _InMemoryClipStore:
    """In-memory backing store for clip/game/tag/user repositories in integration tests."""

    def __init__(self) -> None:
        self.users: dict[UUID, User] = {}
        self.games: dict[UUID, Game] = {}
        self.tags: dict[str, Tag] = {}
        self.clips: dict[UUID, Clip] = {}
        self.like_events: list[tuple[UUID, UUID, datetime]] = []
        self.favorite_events: list[tuple[UUID, UUID, datetime]] = []
        self.view_events: list[tuple[UUID, UUID | None, datetime]] = []
        self.friendships: dict[UUID, Friendship] = {}

    def are_friends(self, user_a_id: UUID, user_b_id: UUID) -> bool:
        if user_a_id == user_b_id:
            return False
        return any(
            f.status == "accepted" and {f.requester_id, f.addressee_id} == {user_a_id, user_b_id}
            for f in self.friendships.values()
        )


class _FakeFriendshipRepo:
    def __init__(self, store: _InMemoryClipStore, _session: AsyncSession) -> None:
        self._store = store

    async def are_friends(self, user_a_id: UUID, user_b_id: UUID) -> bool:
        return self._store.are_friends(user_a_id, user_b_id)


class _FakeUserRepo:
    def __init__(self, store: _InMemoryClipStore, _session: AsyncSession) -> None:
        self._store = store

    async def get_by_id(self, user_id: UUID) -> User | None:
        return self._store.users.get(user_id)


class _FakeGameRepo:
    def __init__(self, store: _InMemoryClipStore, _session: AsyncSession) -> None:
        self._store = store

    async def get_by_id(self, game_id: UUID) -> Game | None:
        return self._store.games.get(game_id)

    async def list_games(
        self,
        *,
        q: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Game], int]:
        games = sorted(self._store.games.values(), key=lambda g: g.name)
        if q and q.strip():
            term = q.strip().lower()
            games = [g for g in games if term in g.name.lower()]
        total = len(games)
        start = (page - 1) * page_size
        return games[start : start + page_size], total


class _FakeTagRepo:
    def __init__(self, store: _InMemoryClipStore, _session: AsyncSession) -> None:
        self._store = store

    async def list_tags(self, *, q: str | None = None, limit: int = 20) -> list[Tag]:
        tags = sorted(self._store.tags.values(), key=lambda t: t.name)
        if q and q.strip():
            term = q.strip().lower()
            tags = [t for t in tags if term in t.name.lower() or term in t.slug]
        return tags[:limit]

    async def get_or_create_many(self, raw_tags: list[str]) -> list[Tag]:
        result: list[Tag] = []
        seen: set[str] = set()
        for raw in raw_tags:
            slug = normalize_tag_slug(raw)
            if not slug or slug in seen:
                continue
            seen.add(slug)
            tag = self._store.tags.get(slug)
            if tag is None:
                tag = Tag(id=uuid4(), name=slug, slug=slug, created_at=datetime.now(UTC))
                self._store.tags[slug] = tag
            result.append(tag)
        return result


class _FakeClipRepo:
    def __init__(self, store: _InMemoryClipStore, _session: AsyncSession) -> None:
        self._store = store

    async def get_by_id(
        self,
        clip_id: UUID,
        *,
        load_relations: bool = True,
    ) -> Clip | None:
        _ = load_relations
        return self._store.clips.get(clip_id)

    async def get_by_slug(self, slug: str) -> Clip | None:
        return next((c for c in self._store.clips.values() if c.slug == slug), None)

    async def get_by_identifier(self, identifier: str) -> Clip | None:
        try:
            clip_id = UUID(identifier)
        except ValueError:
            return await self.get_by_slug(identifier)
        return await self.get_by_id(clip_id)

    async def get_random_public_clip(
        self,
        *,
        game: str | None = None,
        exclude_id: UUID | None = None,
    ) -> Clip | None:
        candidates = [
            c for c in self._store.clips.values() if c.status == "ready" and c.privacy == "public"
        ]
        if game and game.strip():
            cleaned = game.strip()
            try:
                parsed_game_id = UUID(cleaned)
            except ValueError:
                lowered = cleaned.lower()
                candidates = [
                    c
                    for c in candidates
                    if c.game is not None
                    and (c.game.slug.lower() == lowered or lowered in c.game.name.lower())
                ]
            else:
                candidates = [c for c in candidates if c.game_id == parsed_game_id]
        if exclude_id is not None:
            candidates = [c for c in candidates if c.id != exclude_id]
        return candidates[0] if candidates else None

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

    async def replace_tags(self, clip: Clip, tags: list[Tag]) -> None:
        clip.tags = list(tags)

    async def delete(self, clip: Clip) -> None:
        self._store.clips.pop(clip.id, None)

    async def get_user_liked_clip_ids(
        self,
        _user_id: UUID,
        _clip_ids: list[UUID],
    ) -> set[UUID]:
        return set()

    async def get_user_favorited_clip_ids(
        self,
        _user_id: UUID,
        _clip_ids: list[UUID],
    ) -> set[UUID]:
        return set()

    async def get_user_interaction_clip_ids(
        self,
        _user_id: UUID,
        _clip_ids: list[UUID],
    ) -> tuple[set[UUID], set[UUID]]:
        return set(), set()

    async def increment_views(self, clip_id: UUID, *, viewer_id: UUID | None = None) -> int:
        clip = self._store.clips[clip_id]
        clip.views_count += 1
        self._store.view_events.append((clip_id, viewer_id, datetime.now(UTC)))
        return clip.views_count

    @staticmethod
    def _resolve_cutoff(period: str) -> datetime | None:
        if period == "7d":
            return datetime.now(UTC) - timedelta(days=7)
        if period == "30d":
            return datetime.now(UTC) - timedelta(days=30)
        return None

    def _period_counts(self, clip: Clip, cutoff: datetime | None) -> tuple[int, int, int]:
        if cutoff is None:
            return clip.likes_count, clip.favorites_count, clip.views_count
        likes = sum(
            1 for cid, _uid, ts in self._store.like_events if cid == clip.id and ts >= cutoff
        )
        favs = sum(
            1 for cid, _uid, ts in self._store.favorite_events if cid == clip.id and ts >= cutoff
        )
        views = sum(
            1 for cid, _uid, ts in self._store.view_events if cid == clip.id and ts >= cutoff
        )
        return likes, favs, views

    async def get_top_highlight_clip_id(
        self,
        *,
        current_user_id: UUID | None = None,
        period: str = "all",
    ) -> UUID | None:
        clips = [c for c in self._store.clips.values() if c.status == "ready"]
        clips = self._filter_visibility(clips, mine=False, current_user_id=current_user_id)
        cutoff = self._resolve_cutoff(period)
        ranked = self._rank_featured(clips, cutoff=cutoff)
        return ranked[0].id if ranked else None

    def _rank_featured(self, clips: list[Clip], *, cutoff: datetime | None) -> list[Clip]:
        eligible: list[tuple[tuple[int, int, int, int, datetime], Clip]] = []
        for clip in clips:
            likes, favs, _views = self._period_counts(clip, cutoff)
            if favs + likes <= 0:
                continue
            score = favs * 2 + likes
            eligible.append(((score, favs, likes, clip.views_count, clip.created_at), clip))
        eligible.sort(key=lambda item: item[0], reverse=True)
        return [clip for _key, clip in eligible]

    def _rank_most_viewed(self, clips: list[Clip], *, cutoff: datetime | None) -> list[Clip]:
        eligible: list[tuple[tuple[int, int, int, datetime], Clip]] = []
        for clip in clips:
            _likes, _favs, views = self._period_counts(clip, cutoff)
            if views <= 0:
                continue
            rank_key = (views, clip.favorites_count, clip.likes_count, clip.created_at)
            eligible.append((rank_key, clip))
        eligible.sort(key=lambda item: item[0], reverse=True)
        return [clip for _key, clip in eligible]

    async def list_clips(
        self,
        *,
        q: str | None = None,
        game_id: UUID | None = None,
        game_slug: str | None = None,
        tag_slug: str | None = None,
        author_username: str | None = None,
        mine: bool = False,
        favorited_by_user_id: UUID | None = None,
        collection_id: UUID | None = None,
        current_user_id: UUID | None = None,
        sort: str = "recent",
        period: str = "all",
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Clip], int]:
        _ = (favorited_by_user_id, collection_id)
        clips = [c for c in self._store.clips.values() if c.status == "ready"]
        clips = self._filter_visibility(clips, mine=mine, current_user_id=current_user_id)
        clips = self._filter_metadata(
            clips,
            q=q,
            game_id=game_id,
            game_slug=game_slug,
            tag_slug=tag_slug,
            author_username=author_username,
        )
        cutoff = self._resolve_cutoff(period)
        if sort == "featured":
            clips = self._rank_featured(clips, cutoff=cutoff)
        elif sort == "most_viewed":
            clips = self._rank_most_viewed(clips, cutoff=cutoff)
        else:
            if cutoff is not None:
                clips = [c for c in clips if c.created_at >= cutoff]
            if sort == "popular":
                clips.sort(
                    key=lambda c: (
                        c.likes_count * 3 + c.favorites_count * 2 + c.views_count,
                        c.likes_count,
                        c.views_count,
                        c.created_at,
                    ),
                    reverse=True,
                )
            else:
                clips.sort(key=lambda c: c.created_at, reverse=True)
        total = len(clips)
        start = (page - 1) * page_size
        return clips[start : start + page_size], total

    def _filter_visibility(
        self,
        clips: list[Clip],
        *,
        mine: bool,
        current_user_id: UUID | None,
    ) -> list[Clip]:
        if mine and current_user_id is not None:
            return [c for c in clips if c.user_id == current_user_id]
        if current_user_id is None:
            return [c for c in clips if c.privacy == "public"]
        return [
            c
            for c in clips
            if c.privacy == "public"
            or c.user_id == current_user_id
            or (c.privacy == "friends" and self._store.are_friends(current_user_id, c.user_id))
        ]

    @staticmethod
    def _filter_metadata(
        clips: list[Clip],
        *,
        q: str | None,
        game_id: UUID | None,
        game_slug: str | None,
        tag_slug: str | None,
        author_username: str | None,
    ) -> list[Clip]:
        if q and q.strip():
            term = q.strip().lower()
            clips = [
                c
                for c in clips
                if term in c.title.lower()
                or (c.description and term in c.description.lower())
                or (c.game and term in c.game.name.lower())
            ]
        if game_id is not None:
            clips = [c for c in clips if c.game_id == game_id]
        if game_slug and game_slug.strip():
            slug = game_slug.strip().lower()
            clips = [c for c in clips if c.game and c.game.slug == slug]
        if tag_slug and tag_slug.strip():
            ts = tag_slug.strip().lower()
            clips = [c for c in clips if any(t.slug == ts for t in c.tags)]
        if author_username and author_username.strip():
            au = author_username.strip().lower()
            clips = [c for c in clips if c.author.username.lower() == au]
        return clips


@pytest.fixture
def clips_test_env(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    """Provide wired FastAPI app with in-memory clip store and mocked StorageService."""
    store = _InMemoryClipStore()
    now = datetime.now(UTC)

    cs2 = Game(id=uuid4(), name="CS2", slug="cs2", created_at=now)
    valorant = Game(id=uuid4(), name="Valorant", slug="valorant", created_at=now)
    store.games[cs2.id] = cs2
    store.games[valorant.id] = valorant

    owner = User(
        id=uuid4(),
        username="fallen_br",
        email="fallen@clipai.com.br",
        password_hash="hashed",
        display_name="FalleN",
        is_email_verified=True,
        is_active=True,
        is_2fa_enabled=False,
        created_at=now,
        updated_at=now,
    )
    other_user = User(
        id=uuid4(),
        username="coldzera",
        email="cold@clipai.com.br",
        password_hash="hashed",
        display_name="coldzera",
        is_email_verified=True,
        is_active=True,
        is_2fa_enabled=False,
        created_at=now,
        updated_at=now,
    )
    unverified_user = User(
        id=uuid4(),
        username="novato",
        email="novato@clipai.com.br",
        password_hash="hashed",
        is_email_verified=False,
        is_active=True,
        is_2fa_enabled=False,
        created_at=now,
        updated_at=now,
    )
    for user in (owner, other_user, unverified_user):
        store.users[user.id] = user

    monkeypatch.setattr("app.core.dependencies.UserRepository", lambda s: _FakeUserRepo(store, s))
    monkeypatch.setattr(
        "app.services.clip_service.GameRepository", lambda s: _FakeGameRepo(store, s)
    )
    monkeypatch.setattr("app.services.clip_service.TagRepository", lambda s: _FakeTagRepo(store, s))
    monkeypatch.setattr(
        "app.services.clip_service.ClipRepository", lambda s: _FakeClipRepo(store, s)
    )
    monkeypatch.setattr(
        "app.core.privacy.FriendshipRepository", lambda s: _FakeFriendshipRepo(store, s)
    )

    storage_mock = MagicMock(spec=StorageService)
    storage_mock.build_video_key.side_effect = StorageService.build_video_key
    storage_mock.build_thumbnail_key.side_effect = StorageService.build_thumbnail_key
    storage_mock.build_public_url.side_effect = lambda key: f"https://cdn.clipai.test/{key}"
    storage_mock.generate_presigned_upload_url = AsyncMock(
        side_effect=lambda key, _ct, expires_in=600: (
            f"https://r2.test/upload/{key}?exp={expires_in}"
        )
    )

    async def _fake_verify_object(object_key: str) -> StoredObjectMetadata:
        if "thumb." in object_key:
            return StoredObjectMetadata(content_length=180_000, content_type="image/webp")
        return StoredObjectMetadata(content_length=12_000_000, content_type="video/mp4")

    storage_mock.verify_object_exists = AsyncMock(side_effect=_fake_verify_object)
    storage_mock.delete_objects = AsyncMock()

    application = create_app(settings=test_settings)
    db_session = AsyncMock(spec=AsyncSession)

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        yield db_session

    application.dependency_overrides[get_db] = _override_get_db
    application.dependency_overrides[get_clips_storage_service] = lambda: storage_mock
    application.dependency_overrides[get_games_storage_service] = lambda: storage_mock

    return {
        "app": application,
        "store": store,
        "storage": storage_mock,
        "owner": owner,
        "owner_token": create_access_token(owner.id, test_settings),
        "other": other_user,
        "other_token": create_access_token(other_user.id, test_settings),
        "unverified_token": create_access_token(unverified_user.id, test_settings),
        "cs2": cs2,
        "valorant": valorant,
    }


async def test_games_tags_and_upload_confirm_lifecycle(clips_test_env: dict[str, Any]) -> None:
    """Verify games/tags discovery, presigned upload generation, and R2 HeadObject confirm."""
    app = clips_test_env["app"]
    cs2: Game = clips_test_env["cs2"]
    owner_headers = {"Authorization": f"Bearer {clips_test_env['owner_token']}"}
    unverified_headers = {"Authorization": f"Bearer {clips_test_env['unverified_token']}"}
    other_headers = {"Authorization": f"Bearer {clips_test_env['other_token']}"}

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        games_resp = await client.get("/api/v1/games", params={"q": "cs"})
        assert games_resp.status_code == status.HTTP_200_OK
        assert len(games_resp.json()["items"]) == 1
        assert games_resp.json()["items"][0]["slug"] == "cs2"

        # Unverified user blocked from uploading
        blocked = await client.post(
            "/api/v1/clips/upload-url",
            headers=unverified_headers,
            json={
                "title": "Tentativa sem verificacao",
                "video_mime_type": "video/mp4",
                "video_size_bytes": 1000,
                "duration_seconds": 15,
            },
        )
        assert blocked.status_code == status.HTTP_403_FORBIDDEN
        assert blocked.json()["error"]["code"] == "EMAIL_NOT_VERIFIED"

        # Invalid MIME rejected with 415
        bad_mime = await client.post(
            "/api/v1/clips/upload-url",
            headers=owner_headers,
            json={
                "title": "Formato errado",
                "video_mime_type": "video/x-msvideo",
                "video_size_bytes": 1000,
                "duration_seconds": 15,
            },
        )
        assert bad_mime.status_code == status.HTTP_415_UNSUPPORTED_MEDIA_TYPE

        # Valid upload-url request creates pending_upload and signs R2 URLs
        upload_resp = await client.post(
            "/api/v1/clips/upload-url",
            headers=owner_headers,
            json={
                "title": "Clutch 1v4 de AWP na Mirage",
                "description": "Round decisivo",
                "game_id": str(cs2.id),
                "privacy": "public",
                "tags": ["Clutch", "AWP Mirage", "clutch"],
                "video_mime_type": "video/mp4",
                "video_size_bytes": 12_000_000,
                "duration_seconds": 34.5,
                "thumbnail_mime_type": "image/webp",
                "thumbnail_size_bytes": 180_000,
            },
        )
        assert upload_resp.status_code == status.HTTP_201_CREATED
        upload_data = upload_resp.json()
        clip_id = upload_data["clip_id"]
        slug = upload_data["slug"]
        assert upload_data["status"] == "pending_upload"
        assert upload_data["video_upload"]["headers"] == {"Content-Type": "video/mp4"}
        assert upload_data["thumbnail_upload"]["headers"] == {"Content-Type": "image/webp"}

        # Pending clip is hidden from third parties
        hidden = await client.get(f"/api/v1/clips/{slug}", headers=other_headers)
        assert hidden.status_code == status.HTTP_404_NOT_FOUND

        # Non-owner cannot confirm
        forbid_confirm = await client.post(
            f"/api/v1/clips/{clip_id}/confirm-upload",
            headers=other_headers,
        )
        assert forbid_confirm.status_code == status.HTTP_403_FORBIDDEN

        # Owner confirms -> status transitions to ready
        confirm_resp = await client.post(
            f"/api/v1/clips/{clip_id}/confirm-upload",
            headers=owner_headers,
        )
        assert confirm_resp.status_code == status.HTTP_200_OK
        confirmed = confirm_resp.json()
        assert confirmed["status"] == "ready"
        assert confirmed["slug"] == slug
        assert confirmed["tags"] == ["clutch", "awp-mirage"]
        assert confirmed["video_url"].startswith("https://cdn.clipai.test/clips/")

        # Tags endpoint now lists created tags
        tags_resp = await client.get("/api/v1/tags", params={"q": "awp"})
        assert tags_resp.status_code == status.HTTP_200_OK
        assert [t["slug"] for t in tags_resp.json()["items"]] == ["awp-mirage"]


async def test_search_filters_privacy_edit_and_delete(clips_test_env: dict[str, Any]) -> None:
    """Verify search, filters, privacy visibility, edit, delete, and R2 cleanup."""
    app = clips_test_env["app"]
    store: _InMemoryClipStore = clips_test_env["store"]
    storage: MagicMock = clips_test_env["storage"]
    cs2: Game = clips_test_env["cs2"]
    valorant: Game = clips_test_env["valorant"]
    owner_headers = {"Authorization": f"Bearer {clips_test_env['owner_token']}"}
    other_headers = {"Authorization": f"Bearer {clips_test_env['other_token']}"}

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        created: dict[str, dict[str, Any]] = {}
        for title, game, privacy, tags in (
            ("Ace Mirage Publico", cs2, "public", ["ace", "cs2"]),
            ("Clutch Bind Amigos", valorant, "friends", ["clutch"]),
            ("Treino Smoke Oculto", cs2, "unlisted", ["smoke"]),
        ):
            up = await client.post(
                "/api/v1/clips/upload-url",
                headers=owner_headers,
                json={
                    "title": title,
                    "game_id": str(game.id),
                    "privacy": privacy,
                    "tags": tags,
                    "video_mime_type": "video/webm",
                    "video_size_bytes": 5_000_000,
                    "duration_seconds": 20.0,
                },
            )
            assert up.status_code == status.HTTP_201_CREATED
            cid = up.json()["clip_id"]
            conf = await client.post(f"/api/v1/clips/{cid}/confirm", headers=owner_headers)
            assert conf.status_code == status.HTTP_200_OK
            created[privacy] = conf.json()

        # Anonymous sees only public
        anon_list = await client.get("/api/v1/clips")
        assert anon_list.status_code == status.HTTP_200_OK
        assert [c["privacy"] for c in anon_list.json()["items"]] == ["public"]

        # Logged-in non-friend sees only public (NOT owner's friends or unlisted)
        other_list = await client.get("/api/v1/clips", headers=other_headers)
        assert {c["privacy"] for c in other_list.json()["items"]} == {"public"}

        # Owner sees all 3 with mine=true
        mine_list = await client.get("/api/v1/clips", params={"mine": True}, headers=owner_headers)
        assert mine_list.json()["total"] == 3

        # Search by q, game slug, tag, and author
        filtered = await client.get(
            "/api/v1/clips",
            params={"q": "mirage", "game": "cs2", "tag": "ace", "author": "fallen_br"},
        )
        assert filtered.json()["total"] == 1
        assert filtered.json()["items"][0]["slug"] == created["public"]["slug"]

        # Detail privacy: unlisted accessible anonymously, friends blocked for anon (401)
        # and logged-in non-friends (403)
        unlisted_slug = created["unlisted"]["slug"]
        friends_slug = created["friends"]["slug"]
        assert (await client.get(f"/api/v1/clips/{unlisted_slug}")).status_code == 200
        assert (await client.get(f"/api/v1/clips/{friends_slug}")).status_code == 401
        non_friend_detail = await client.get(f"/api/v1/clips/{friends_slug}", headers=other_headers)
        assert non_friend_detail.status_code == 403
        assert "amigos" in non_friend_detail.json()["error"]["message"].lower()

        # Once accepted friendship exists, friend sees friends-only clip in list and detail
        friendship = Friendship(
            id=uuid4(),
            requester_id=clips_test_env["owner"].id,
            addressee_id=clips_test_env["other"].id,
            status="accepted",
            created_at=datetime.now(UTC),
            updated_at=datetime.now(UTC),
        )
        store.friendships[friendship.id] = friendship
        friend_list = await client.get("/api/v1/clips", headers=other_headers)
        assert {c["privacy"] for c in friend_list.json()["items"]} == {"public", "friends"}
        assert (
            await client.get(f"/api/v1/clips/{friends_slug}", headers=other_headers)
        ).status_code == 200

        # Edit clip (owner ok, non-owner 403)
        pub_id = created["public"]["id"]
        forbid_patch = await client.patch(
            f"/api/v1/clips/{pub_id}",
            headers=other_headers,
            json={"title": "Tentativa"},
        )
        assert forbid_patch.status_code == status.HTTP_403_FORBIDDEN

        patch_resp = await client.patch(
            f"/api/v1/clips/{pub_id}",
            headers=owner_headers,
            json={"title": "Ace Mirage Atualizado", "tags": ["highlight"], "privacy": "unlisted"},
        )
        assert patch_resp.status_code == status.HTTP_200_OK
        assert patch_resp.json()["title"] == "Ace Mirage Atualizado"
        assert patch_resp.json()["tags"] == ["highlight"]
        assert patch_resp.json()["privacy"] == "unlisted"

        # Delete clip removes from DB and calls R2 delete_objects
        forbid_del = await client.delete(f"/api/v1/clips/{pub_id}", headers=other_headers)
        assert forbid_del.status_code == status.HTTP_403_FORBIDDEN

        del_resp = await client.delete(f"/api/v1/clips/{pub_id}", headers=owner_headers)
        assert del_resp.status_code == status.HTTP_204_NO_CONTENT
        assert UUID(pub_id) not in store.clips
        storage.delete_objects.assert_awaited()


async def test_confirm_head_object_failure_and_upload_rate_limit(
    clips_test_env: dict[str, Any],
) -> None:
    """Mark clip failed on HeadObject error and enforce 10/hour upload-url rate limit."""
    app = clips_test_env["app"]
    store: _InMemoryClipStore = clips_test_env["store"]
    storage: MagicMock = clips_test_env["storage"]
    owner_headers = {"Authorization": f"Bearer {clips_test_env['owner_token']}"}

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        up = await client.post(
            "/api/v1/clips/upload-url",
            headers=owner_headers,
            json={
                "title": "Falha no R2",
                "video_mime_type": "video/mp4",
                "video_size_bytes": 2_000_000,
                "duration_seconds": 12.0,
            },
        )
        clip_id = up.json()["clip_id"]

        storage.verify_object_exists.side_effect = _upload_verification_error()
        fail_confirm = await client.post(
            f"/api/v1/clips/{clip_id}/confirm-upload",
            headers=owner_headers,
        )
        assert fail_confirm.status_code == status.HTTP_400_BAD_REQUEST
        assert fail_confirm.json()["error"]["code"] == "UPLOAD_VERIFICATION_FAILED"
        assert store.clips[UUID(clip_id)].status == "failed"

        # Reset storage mock and hit 10/hour upload-url limit (1 used above + 9 more)
        storage.verify_object_exists.side_effect = lambda key: (
            StoredObjectMetadata(content_length=180_000, content_type="image/webp")
            if "thumb." in key
            else StoredObjectMetadata(content_length=1_000_000, content_type="video/mp4")
        )
        for idx in range(9):
            resp = await client.post(
                "/api/v1/clips/upload-url",
                headers=owner_headers,
                json={
                    "title": f"Clipe {idx}",
                    "video_mime_type": "video/mp4",
                    "video_size_bytes": 1_000_000,
                    "duration_seconds": 10.0,
                },
            )
            assert resp.status_code == status.HTTP_201_CREATED
            cid = resp.json()["clip_id"]
            await client.post(f"/api/v1/clips/{cid}/confirm-upload", headers=owner_headers)

        limited = await client.post(
            "/api/v1/clips/upload-url",
            headers=owner_headers,
            json={
                "title": "Excedeu limite",
                "video_mime_type": "video/mp4",
                "video_size_bytes": 1_000_000,
                "duration_seconds": 10.0,
            },
        )
        assert limited.status_code == status.HTTP_429_TOO_MANY_REQUESTS
        assert limited.json()["error"]["code"] == "RATE_LIMIT_EXCEEDED"


async def test_cancel_upload_removes_pending_clip_and_r2_objects_and_guards_ready(
    clips_test_env: dict[str, Any],
) -> None:
    """Verify POST /clips/{id}/cancel-upload cleans DB + R2 and rejects ready/non-owner."""
    app = clips_test_env["app"]
    store: _InMemoryClipStore = clips_test_env["store"]
    storage: MagicMock = clips_test_env["storage"]
    cs2: Game = clips_test_env["cs2"]
    owner_headers = {"Authorization": f"Bearer {clips_test_env['owner_token']}"}
    other_headers = {"Authorization": f"Bearer {clips_test_env['other_token']}"}

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        up = await client.post(
            "/api/v1/clips/upload-url",
            headers=owner_headers,
            json={
                "title": "Envio cancelado no meio",
                "game_id": str(cs2.id),
                "video_mime_type": "video/mp4",
                "video_size_bytes": 5_000_000,
                "duration_seconds": 15.0,
                "thumbnail_mime_type": "image/webp",
                "thumbnail_size_bytes": 120_000,
            },
        )
        assert up.status_code == status.HTTP_201_CREATED
        pending_id = up.json()["clip_id"]
        pending_clip = store.clips[UUID(pending_id)]
        expected_keys = [pending_clip.video_object_key, pending_clip.thumbnail_object_key]

        forbid_cancel = await client.post(
            f"/api/v1/clips/{pending_id}/cancel-upload",
            headers=other_headers,
        )
        assert forbid_cancel.status_code == status.HTTP_403_FORBIDDEN

        cancel_resp = await client.post(
            f"/api/v1/clips/{pending_id}/cancel-upload",
            headers=owner_headers,
        )
        assert cancel_resp.status_code == status.HTTP_204_NO_CONTENT
        assert UUID(pending_id) not in store.clips
        storage.delete_objects.assert_awaited_with(expected_keys)

        missing_cancel = await client.post(
            f"/api/v1/clips/{pending_id}/cancel-upload",
            headers=owner_headers,
        )
        assert missing_cancel.status_code == status.HTTP_404_NOT_FOUND

        # Ready clips cannot be deleted via cancel-upload
        up_ready = await client.post(
            "/api/v1/clips/upload-url",
            headers=owner_headers,
            json={
                "title": "Envio finalizado",
                "game_id": str(cs2.id),
                "video_mime_type": "video/mp4",
                "video_size_bytes": 5_000_000,
                "duration_seconds": 15.0,
            },
        )
        ready_id = up_ready.json()["clip_id"]
        confirm_resp = await client.post(
            f"/api/v1/clips/{ready_id}/confirm-upload",
            headers=owner_headers,
        )
        assert confirm_resp.status_code == status.HTTP_200_OK

        cancel_ready = await client.post(
            f"/api/v1/clips/{ready_id}/cancel-upload",
            headers=owner_headers,
        )
        assert cancel_ready.status_code == status.HTTP_400_BAD_REQUEST
        assert cancel_ready.json()["error"]["code"] == "BAD_REQUEST"
        assert UUID(ready_id) in store.clips


def _upload_verification_error() -> Exception:
    from app.core.exceptions import AppError

    return AppError(
        status_code=status.HTTP_400_BAD_REQUEST,
        code="UPLOAD_VERIFICATION_FAILED",
        message="Não foi possível confirmar o envio do arquivo no servidor de mídia.",
    )


async def test_featured_most_viewed_period_filtering_and_top_highlight_flag(
    clips_test_env: dict[str, Any],
) -> None:
    """Validate featured weighting (favorites*2+likes), most_viewed, temporal window, and badge."""
    app = clips_test_env["app"]
    store: _InMemoryClipStore = clips_test_env["store"]
    owner: User = clips_test_env["owner"]
    other: User = clips_test_env["other"]
    cs2: Game = clips_test_env["cs2"]
    now = datetime.now(UTC)

    def add_clip(
        *,
        slug: str,
        title: str,
        likes: int,
        favorites: int,
        views: int,
        created_at: datetime,
    ) -> Clip:
        clip_id = uuid4()
        clip = Clip(
            id=clip_id,
            slug=slug,
            user_id=owner.id,
            game_id=cs2.id,
            title=title,
            description=None,
            status="ready",
            privacy="public",
            video_object_key=f"clips/{owner.id}/{clip_id}/video.mp4",
            thumbnail_object_key=None,
            file_size_bytes=5_000_000,
            duration_seconds=Decimal("20.00"),
            mime_type="video/mp4",
            technical_metadata={},
            views_count=views,
            likes_count=likes,
            favorites_count=favorites,
            author=owner,
            game=cs2,
            tags=[],
            created_at=created_at,
            updated_at=created_at,
        )
        store.clips[clip_id] = clip
        return clip

    # 1) Zero-engagement clip must be excluded from both featured and most_viewed
    add_clip(
        slug="zero-clip",
        title="Sem Interacao",
        likes=0,
        favorites=0,
        views=0,
        created_at=now,
    )
    # 2) More favorites -> wins featured all-time (4*2 + 2 = 10 > 0*2 + 7 = 7)
    fav_heavy = add_clip(
        slug="fav-heavy",
        title="Favoritado Historico",
        likes=2,
        favorites=4,
        views=50,
        created_at=now - timedelta(days=5),
    )
    # 3) Higher likes, fewer favorites, recent interactions within 7d
    recent_hero = add_clip(
        slug="recent-hero",
        title="Destaque da Semana",
        likes=7,
        favorites=0,
        views=120,
        created_at=now - timedelta(days=15),
    )
    # 4) Views-only clip -> excluded from featured, ranked #1 in most_viewed all-time
    most_viewed_all = add_clip(
        slug="views-only",
        title="Mais Visto Geral",
        likes=0,
        favorites=0,
        views=300,
        created_at=now - timedelta(days=25),
    )

    # Temporal events: fav_heavy had interactions 12 days ago; recent_hero had 2 favs 2 days ago
    old_ts = now - timedelta(days=12)
    recent_ts = now - timedelta(days=2)
    for _ in range(4):
        store.favorite_events.append((fav_heavy.id, other.id, old_ts))
    for _ in range(2):
        store.like_events.append((fav_heavy.id, other.id, old_ts))

    for _ in range(2):
        store.favorite_events.append((recent_hero.id, other.id, recent_ts))
    for _ in range(5):
        store.like_events.append((recent_hero.id, other.id, recent_ts))

    # View events: fav_heavy got 10 views in last 7d, most_viewed_all got 30 views 15 days ago
    for _ in range(10):
        store.view_events.append((fav_heavy.id, None, recent_ts))
    for _ in range(30):
        store.view_events.append((most_viewed_all.id, None, old_ts))

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        # Featured All Time: fav_heavy (#1) then recent_hero (#2); zero-clip & views-only excluded
        featured_all = await client.get("/api/v1/clips?sort=featured&period=all")
        assert featured_all.status_code == status.HTTP_200_OK
        all_items = featured_all.json()["items"]
        assert [item["slug"] for item in all_items] == ["fav-heavy", "recent-hero"]
        assert [item["is_top_highlight"] for item in all_items] == [True, False]

        # Featured 7d: recent_hero (#1 in 7d) is promoted; 12d old interactions are excluded
        featured_7d = await client.get("/api/v1/clips?sort=featured&period=7d")
        assert featured_7d.status_code == status.HTTP_200_OK
        items_7d = featured_7d.json()["items"]
        assert [item["slug"] for item in items_7d] == ["recent-hero"]
        assert items_7d[0]["is_top_highlight"] is True

        # Most Viewed All Time: views-only (#1), recent-hero (#2), fav-heavy (#3)
        mv_all = await client.get("/api/v1/clips?sort=most_viewed&period=all")
        assert mv_all.status_code == status.HTTP_200_OK
        mv_all_items = mv_all.json()["items"]
        assert [item["slug"] for item in mv_all_items] == [
            "views-only",
            "recent-hero",
            "fav-heavy",
        ]
        # Top highlight badge still belongs only to global #1 highlight (fav-heavy)
        assert [item["is_top_highlight"] for item in mv_all_items] == [False, False, True]

        # Most Viewed 7d: only fav_heavy has views in last 7 days
        mv_7d = await client.get("/api/v1/clips?sort=most_viewed&period=7d")
        assert mv_7d.status_code == status.HTTP_200_OK
        assert [item["slug"] for item in mv_7d.json()["items"]] == ["fav-heavy"]

        # Recent pagination page 2 does NOT award a fake highlight badge
        page_2 = await client.get("/api/v1/clips?sort=recent&page=2&page_size=2")
        assert page_2.status_code == status.HTTP_200_OK
        assert all(item["is_top_highlight"] is False for item in page_2.json()["items"])

        # Invalid period is rejected with 422
        invalid_period = await client.get("/api/v1/clips?sort=featured&period=99d")
        assert invalid_period.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_technical_metadata_and_file_size_restricted_to_clip_owner(
    clips_test_env: dict[str, Any],
) -> None:
    """Expose technical_metadata and file_size_bytes only to clip owner on detail and list."""
    app = clips_test_env["app"]
    cs2: Game = clips_test_env["cs2"]
    owner_headers = {"Authorization": f"Bearer {clips_test_env['owner_token']}"}
    other_headers = {"Authorization": f"Bearer {clips_test_env['other_token']}"}

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        up_resp = await client.post(
            "/api/v1/clips/upload-url",
            headers=owner_headers,
            json={
                "title": "Ace na Overpass",
                "game_id": str(cs2.id),
                "privacy": "public",
                "tags": ["ace"],
                "video_mime_type": "video/mp4",
                "video_size_bytes": 12_000_000,
                "duration_seconds": 32.5,
                "technical_metadata": {
                    "codec": "h264",
                    "container": "mp4",
                    "width": 1920,
                    "height": 1080,
                    "resolution_label": "1080p",
                    "fps": 60,
                    "bitrate_kbps": 11180,
                    "audio_codec": "aac",
                    "audio_channels": 2,
                    "aspect_ratio": "16:9",
                },
            },
        )
        assert up_resp.status_code == status.HTTP_201_CREATED
        clip_id = up_resp.json()["clip_id"]
        slug = up_resp.json()["slug"]

        confirm_resp = await client.post(
            f"/api/v1/clips/{clip_id}/confirm-upload",
            headers=owner_headers,
        )
        assert confirm_resp.status_code == status.HTTP_200_OK
        assert confirm_resp.json()["file_size_bytes"] == 12_000_000
        assert confirm_resp.json()["technical_metadata"]["codec"] == "h264"

        # 1) Owner receives technical_metadata and file_size_bytes on detail and list
        owner_detail = await client.get(f"/api/v1/clips/{slug}", headers=owner_headers)
        assert owner_detail.status_code == status.HTTP_200_OK
        owner_detail_json = owner_detail.json()
        assert owner_detail_json["file_size_bytes"] == 12_000_000
        assert owner_detail_json["technical_metadata"] is not None
        assert owner_detail_json["technical_metadata"]["resolution_label"] == "1080p"
        assert owner_detail_json["duration_seconds"] == 32.5

        owner_list = await client.get("/api/v1/clips", headers=owner_headers)
        assert owner_list.status_code == status.HTTP_200_OK
        owner_item = owner_list.json()["items"][0]
        assert owner_item["slug"] == slug
        assert owner_item["file_size_bytes"] == 12_000_000
        assert owner_item["technical_metadata"] is not None
        assert owner_item["technical_metadata"]["codec"] == "h264"
        assert owner_item["duration_seconds"] == 32.5

        # 2) Other authenticated user receives None on detail and list
        other_detail = await client.get(f"/api/v1/clips/{slug}", headers=other_headers)
        assert other_detail.status_code == status.HTTP_200_OK
        other_detail_json = other_detail.json()
        assert other_detail_json["file_size_bytes"] is None
        assert other_detail_json["technical_metadata"] is None
        assert other_detail_json["duration_seconds"] == 32.5

        other_list = await client.get("/api/v1/clips", headers=other_headers)
        assert other_list.status_code == status.HTTP_200_OK
        other_item = other_list.json()["items"][0]
        assert other_item["slug"] == slug
        assert other_item["file_size_bytes"] is None
        assert other_item["technical_metadata"] is None
        assert other_item["duration_seconds"] == 32.5

        # 3) Anonymous visitor receives None on detail and list
        anon_detail = await client.get(f"/api/v1/clips/{slug}")
        assert anon_detail.status_code == status.HTTP_200_OK
        anon_detail_json = anon_detail.json()
        assert anon_detail_json["file_size_bytes"] is None
        assert anon_detail_json["technical_metadata"] is None
        assert anon_detail_json["duration_seconds"] == 32.5

        anon_list = await client.get("/api/v1/clips")
        assert anon_list.status_code == status.HTTP_200_OK
        anon_item = anon_list.json()["items"][0]
        assert anon_item["slug"] == slug
        assert anon_item["file_size_bytes"] is None
        assert anon_item["technical_metadata"] is None
        assert anon_item["duration_seconds"] == 32.5


def _seed_test_clip(
    store: _InMemoryClipStore,
    *,
    owner: User,
    game: Game,
    slug: str,
    title: str,
    status_val: str = "ready",
    privacy: str = "public",
    likes: int = 0,
    views: int = 0,
    created_at: datetime | None = None,
) -> Clip:
    ts = created_at or datetime.now(UTC)
    clip_id = uuid4()
    clip = Clip(
        id=clip_id,
        slug=slug,
        user_id=owner.id,
        game_id=game.id,
        title=title,
        description=None,
        status=status_val,
        privacy=privacy,
        video_object_key=f"clips/{owner.id}/{clip_id}/video.mp4",
        thumbnail_object_key=None,
        file_size_bytes=5_000_000,
        duration_seconds=Decimal("20.00"),
        mime_type="video/mp4",
        technical_metadata={},
        views_count=views,
        likes_count=likes,
        favorites_count=0,
        author=owner,
        game=game,
        tags=[],
        created_at=ts,
        updated_at=ts,
    )
    store.clips[clip_id] = clip
    return clip


async def test_random_clip_endpoint_filters_and_empty_state(
    clips_test_env: dict[str, Any],
) -> None:
    """Verify GET /api/v1/clips/random with game, exclude_id, and 404 when empty."""
    app = clips_test_env["app"]
    store: _InMemoryClipStore = clips_test_env["store"]
    owner: User = clips_test_env["owner"]
    cs2: Game = clips_test_env["cs2"]
    valorant: Game = clips_test_env["valorant"]

    # Non-public or non-ready clips must never be returned by /clips/random
    _seed_test_clip(
        store,
        owner=owner,
        game=cs2,
        slug="pending-clip",
        title="Pendente",
        status_val="pending_upload",
        privacy="public",
    )
    _seed_test_clip(
        store,
        owner=owner,
        game=cs2,
        slug="friends-clip",
        title="Amigos",
        privacy="friends",
    )
    _seed_test_clip(
        store,
        owner=owner,
        game=cs2,
        slug="unlisted-clip",
        title="Nao Listado",
        privacy="unlisted",
    )

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        empty_resp = await client.get("/api/v1/clips/random")
        assert empty_resp.status_code == status.HTTP_404_NOT_FOUND
        assert empty_resp.json()["error"]["code"] == "RESOURCE_NOT_FOUND"

        cs2_one = _seed_test_clip(store, owner=owner, game=cs2, slug="cs2-one", title="CS2 Um")
        cs2_two = _seed_test_clip(store, owner=owner, game=cs2, slug="cs2-two", title="CS2 Dois")
        val_one = _seed_test_clip(
            store, owner=owner, game=valorant, slug="val-one", title="Valorant Um"
        )

        any_resp = await client.get("/api/v1/clips/random")
        assert any_resp.status_code == status.HTTP_200_OK
        assert any_resp.json()["privacy"] == "public"
        assert any_resp.json()["technical_metadata"] is None
        assert any_resp.json()["file_size_bytes"] is None

        val_resp = await client.get("/api/v1/clips/random", params={"game": "Valorant"})
        assert val_resp.status_code == status.HTTP_200_OK
        assert val_resp.json()["id"] == str(val_one.id)

        excluded_resp = await client.get(
            "/api/v1/clips/random",
            params={"game": "cs2", "exclude_id": str(cs2_one.id)},
        )
        assert excluded_resp.status_code == status.HTTP_200_OK
        assert excluded_resp.json()["id"] == str(cs2_two.id)

        no_more_val = await client.get(
            "/api/v1/clips/random",
            params={"game": "valorant", "exclude_id": str(val_one.id)},
        )
        assert no_more_val.status_code == status.HTTP_404_NOT_FOUND

        bad_uuid = await client.get("/api/v1/clips/random", params={"exclude_id": "invalid"})
        assert bad_uuid.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT


async def test_list_clips_popular_with_period_7d_filters_old_clips(
    clips_test_env: dict[str, Any],
) -> None:
    """Verify GET /api/v1/clips?sort=popular&period=7d returns only clips created in last 7 days."""
    app = clips_test_env["app"]
    store: _InMemoryClipStore = clips_test_env["store"]
    owner: User = clips_test_env["owner"]
    cs2: Game = clips_test_env["cs2"]
    now = datetime.now(UTC)

    _seed_test_clip(
        store,
        owner=owner,
        game=cs2,
        slug="old-viral",
        title="Viral Antigo",
        likes=50,
        views=500,
        created_at=now - timedelta(days=15),
    )
    _seed_test_clip(
        store,
        owner=owner,
        game=cs2,
        slug="week-top",
        title="Top da Semana",
        likes=10,
        views=40,
        created_at=now - timedelta(days=2),
    )
    _seed_test_clip(
        store,
        owner=owner,
        game=cs2,
        slug="week-second",
        title="Segundo da Semana",
        likes=2,
        views=10,
        created_at=now - timedelta(days=1),
    )

    async with AsyncClient(
        transport=ASGITransport(app=app), base_url="http://testserver"
    ) as client:
        all_resp = await client.get("/api/v1/clips", params={"sort": "popular", "period": "all"})
        assert all_resp.status_code == status.HTTP_200_OK
        assert [item["slug"] for item in all_resp.json()["items"]] == [
            "old-viral",
            "week-top",
            "week-second",
        ]

        week_resp = await client.get("/api/v1/clips", params={"sort": "popular", "period": "7d"})
        assert week_resp.status_code == status.HTTP_200_OK
        assert [item["slug"] for item in week_resp.json()["items"]] == [
            "week-top",
            "week-second",
        ]
