"""End-to-end integration tests for /api/v1/clips/{clip_id}/timeline-reactions."""

from collections import Counter
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest
from fastapi import status
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.database import get_db
from app.core.security import create_access_token
from app.main import create_app
from app.models.clip import Clip
from app.models.user import User
from app.repositories.timeline_reaction_repository import TimelineReactionBucket


class _InMemoryTimelineReactionStore:
    """In-memory backing store for timeline reaction integration tests."""

    def __init__(self) -> None:
        self.users: dict[UUID, User] = {}
        self.clips: dict[UUID, Clip] = {}
        self.friend_pairs: set[frozenset[UUID]] = set()
        # Unique set of (clip_id, user_id, timestamp_seconds, emoji)
        self.reactions: set[tuple[UUID, UUID, int, str]] = set()


class _FakeUserRepo:
    def __init__(self, store: _InMemoryTimelineReactionStore, _session: AsyncSession) -> None:
        self._store = store

    async def get_by_id(self, user_id: UUID) -> User | None:
        return self._store.users.get(user_id)


class _FakeClipRepo:
    def __init__(self, store: _InMemoryTimelineReactionStore, _session: AsyncSession) -> None:
        self._store = store

    async def get_by_id(self, clip_id: UUID, *, load_relations: bool = True) -> Clip | None:
        _ = load_relations
        return self._store.clips.get(clip_id)


class _FakeTimelineReactionRepo:
    def __init__(self, store: _InMemoryTimelineReactionStore, _session: AsyncSession) -> None:
        self._store = store

    async def list_aggregated(
        self,
        clip_id: UUID,
        *,
        current_user_id: UUID | None = None,
    ) -> list[TimelineReactionBucket]:
        counts: Counter[tuple[int, str]] = Counter()
        reacted_buckets: set[tuple[int, str]] = set()
        for r_clip_id, r_user_id, ts, emoji in self._store.reactions:
            if r_clip_id != clip_id:
                continue
            key = (ts, emoji)
            counts[key] += 1
            if current_user_id is not None and r_user_id == current_user_id:
                reacted_buckets.add(key)

        ordered = sorted(
            counts.items(),
            key=lambda entry: (entry[0][0], -entry[1], entry[0][1]),
        )
        return [
            TimelineReactionBucket(
                timestamp_seconds=ts,
                emoji=emoji,
                count=count,
                user_reacted=(ts, emoji) in reacted_buckets,
            )
            for (ts, emoji), count in ordered
        ]

    async def toggle_reaction(
        self,
        *,
        clip_id: UUID,
        user_id: UUID,
        timestamp_seconds: int,
        emoji: str,
    ) -> tuple[bool, int]:
        key = (clip_id, user_id, timestamp_seconds, emoji)
        if key in self._store.reactions:
            self._store.reactions.remove(key)
            active = False
        else:
            self._store.reactions.add(key)
            active = True

        count = sum(
            1
            for r_clip_id, _r_user_id, r_ts, r_emoji in self._store.reactions
            if r_clip_id == clip_id and r_ts == timestamp_seconds and r_emoji == emoji
        )
        return active, count


@pytest.fixture
def timeline_reactions_env(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    """Build FastAPI app with mocked repositories for timeline reaction HTTP tests."""
    store = _InMemoryTimelineReactionStore()
    now = datetime.now(UTC)

    owner = User(
        id=uuid4(),
        username="fallen_br",
        email="fallen@clipai.com.br",
        password_hash="hashed",
        display_name="FalleN",
        is_email_verified=True,
        is_active=True,
        is_admin=False,
        is_2fa_enabled=False,
        created_at=now,
        updated_at=now,
    )
    viewer_a = User(
        id=uuid4(),
        username="fer_br",
        email="fer@clipai.com.br",
        password_hash="hashed",
        display_name="fer",
        is_email_verified=True,
        is_active=True,
        is_admin=False,
        is_2fa_enabled=False,
        created_at=now,
        updated_at=now,
    )
    viewer_b = User(
        id=uuid4(),
        username="coldzera",
        email="cold@clipai.com.br",
        password_hash="hashed",
        display_name="coldzera",
        is_email_verified=True,
        is_active=True,
        is_admin=False,
        is_2fa_enabled=False,
        created_at=now,
        updated_at=now,
    )
    for user in (owner, viewer_a, viewer_b):
        store.users[user.id] = user
    store.friend_pairs.add(frozenset({owner.id, viewer_a.id}))

    public_clip = Clip(
        id=uuid4(),
        slug="clutch-mirage",
        user_id=owner.id,
        game_id=None,
        title="Clutch 1v4 na Mirage",
        description=None,
        status="ready",
        privacy="public",
        video_object_key=f"clips/{owner.id}/public/video.mp4",
        thumbnail_object_key=None,
        file_size_bytes=5_000_000,
        duration_seconds=Decimal("34.20"),
        mime_type="video/mp4",
        technical_metadata={},
        views_count=50,
        likes_count=10,
        favorites_count=2,
        created_at=now,
        updated_at=now,
    )
    friends_clip = Clip(
        id=uuid4(),
        slug="friends-only-clip",
        user_id=owner.id,
        game_id=None,
        title="Clipe só para amigos",
        description=None,
        status="ready",
        privacy="friends",
        video_object_key=f"clips/{owner.id}/friends/video.mp4",
        thumbnail_object_key=None,
        file_size_bytes=5_000_000,
        duration_seconds=Decimal("20.00"),
        mime_type="video/mp4",
        technical_metadata={},
        views_count=5,
        likes_count=1,
        favorites_count=0,
        created_at=now,
        updated_at=now,
    )
    pending_clip = Clip(
        id=uuid4(),
        slug="pending-clip",
        user_id=owner.id,
        game_id=None,
        title="Upload pendente",
        description=None,
        status="pending_upload",
        privacy="public",
        video_object_key=f"clips/{owner.id}/pending/video.mp4",
        thumbnail_object_key=None,
        file_size_bytes=5_000_000,
        duration_seconds=Decimal("15.00"),
        mime_type="video/mp4",
        technical_metadata={},
        views_count=0,
        likes_count=0,
        favorites_count=0,
        created_at=now,
        updated_at=now,
    )
    for clip in (public_clip, friends_clip, pending_clip):
        store.clips[clip.id] = clip

    async def _fake_are_friends(_session: AsyncSession, user_a_id: UUID, user_b_id: UUID) -> bool:
        return frozenset({user_a_id, user_b_id}) in store.friend_pairs

    monkeypatch.setattr(
        "app.core.dependencies.UserRepository",
        lambda session: _FakeUserRepo(store, session),
    )
    monkeypatch.setattr(
        "app.services.timeline_reaction_service.ClipRepository",
        lambda session: _FakeClipRepo(store, session),
    )
    monkeypatch.setattr(
        "app.services.timeline_reaction_service.TimelineReactionRepository",
        lambda session: _FakeTimelineReactionRepo(store, session),
    )
    monkeypatch.setattr(
        "app.services.timeline_reaction_service.are_friends",
        _fake_are_friends,
    )

    application = create_app(settings=test_settings)
    fake_session = AsyncMock(spec=AsyncSession)

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        yield fake_session

    application.dependency_overrides[get_db] = _override_get_db

    def _headers(user: User) -> dict[str, str]:
        return {"Authorization": f"Bearer {create_access_token(user.id, test_settings)}"}

    return {
        "app": application,
        "public_clip": public_clip,
        "friends_clip": friends_clip,
        "pending_clip": pending_clip,
        "owner_headers": _headers(owner),
        "friend_headers": _headers(viewer_a),
        "stranger_headers": _headers(viewer_b),
    }


async def test_timeline_reactions_creation_toggle_validation_and_aggregation(
    timeline_reactions_env: dict[str, Any],
) -> None:
    """Cover auth 401, clip 404, 422 emoji/bounds validation, atomic toggle, and aggregation."""
    app = timeline_reactions_env["app"]
    public_clip: Clip = timeline_reactions_env["public_clip"]
    friends_clip: Clip = timeline_reactions_env["friends_clip"]
    pending_clip: Clip = timeline_reactions_env["pending_clip"]
    owner_headers = timeline_reactions_env["owner_headers"]
    friend_headers = timeline_reactions_env["friend_headers"]
    stranger_headers = timeline_reactions_env["stranger_headers"]

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # 1. Unauthenticated POST returns 401
        unauth_resp = await client.post(
            f"/api/v1/clips/{public_clip.id}/timeline-reactions",
            json={"timestampSeconds": 12, "emoji": "🔥"},
        )
        assert unauth_resp.status_code == status.HTTP_401_UNAUTHORIZED
        assert unauth_resp.json()["error"]["code"] == "INVALID_TOKEN"

        # 2. Missing clip and non-ready clip return 404
        missing_id = uuid4()
        missing_get = await client.get(f"/api/v1/clips/{missing_id}/timeline-reactions")
        assert missing_get.status_code == status.HTTP_404_NOT_FOUND
        assert missing_get.json()["error"]["code"] == "RESOURCE_NOT_FOUND"

        missing_post = await client.post(
            f"/api/v1/clips/{missing_id}/timeline-reactions",
            headers=owner_headers,
            json={"timestampSeconds": 12, "emoji": "🔥"},
        )
        assert missing_post.status_code == status.HTTP_404_NOT_FOUND

        pending_get = await client.get(f"/api/v1/clips/{pending_clip.id}/timeline-reactions")
        assert pending_get.status_code == status.HTTP_404_NOT_FOUND

        # 3. 422 validation: invalid emoji, negative timestamp, and timestamp > ceil(duration)
        bad_emoji = await client.post(
            f"/api/v1/clips/{public_clip.id}/timeline-reactions",
            headers=owner_headers,
            json={"timestampSeconds": 12, "emoji": "👍"},
        )
        assert bad_emoji.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        assert bad_emoji.json()["error"]["code"] == "VALIDATION_ERROR"

        negative_ts = await client.post(
            f"/api/v1/clips/{public_clip.id}/timeline-reactions",
            headers=owner_headers,
            json={"timestampSeconds": -1, "emoji": "🔥"},
        )
        assert negative_ts.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT

        # duration_seconds is 34.20 -> ceil is 35, so 36 fails with 422 while 35 succeeds
        over_duration = await client.post(
            f"/api/v1/clips/{public_clip.id}/timeline-reactions",
            headers=owner_headers,
            json={"timestampSeconds": 36, "emoji": "🎯"},
        )
        assert over_duration.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        assert over_duration.json()["error"]["code"] == "VALIDATION_ERROR"
        assert over_duration.json()["error"]["details"][0]["field"] == "timestampSeconds"

        at_ceil = await client.post(
            f"/api/v1/clips/{public_clip.id}/timeline-reactions",
            headers=owner_headers,
            json={"timestampSeconds": 35, "emoji": "🎯"},
        )
        assert at_ceil.status_code == status.HTTP_200_OK
        assert at_ceil.json() == {
            "active": True,
            "timestampSeconds": 35,
            "emoji": "🎯",
            "count": 1,
        }

        # 4. Creation and multi-user aggregation at second 12 and second 4
        add_1 = await client.post(
            f"/api/v1/clips/{public_clip.id}/timeline-reactions",
            headers=owner_headers,
            json={"timestampSeconds": 12, "emoji": "🔥"},
        )
        assert add_1.status_code == status.HTTP_200_OK
        assert add_1.json() == {
            "active": True,
            "timestampSeconds": 12,
            "emoji": "🔥",
            "count": 1,
        }

        add_2 = await client.post(
            f"/api/v1/clips/{public_clip.id}/timeline-reactions",
            headers=friend_headers,
            json={"timestampSeconds": 12, "emoji": "🔥"},
        )
        assert add_2.status_code == status.HTTP_200_OK
        assert add_2.json() == {
            "active": True,
            "timestampSeconds": 12,
            "emoji": "🔥",
            "count": 2,
        }

        add_3 = await client.post(
            f"/api/v1/clips/{public_clip.id}/timeline-reactions",
            headers=stranger_headers,
            json={"timestampSeconds": 12, "emoji": "💀"},
        )
        assert add_3.status_code == status.HTTP_200_OK
        assert add_3.json()["count"] == 1

        add_4 = await client.post(
            f"/api/v1/clips/{public_clip.id}/timeline-reactions",
            headers=friend_headers,
            json={"timestampSeconds": 4, "emoji": "😂"},
        )
        assert add_4.status_code == status.HTTP_200_OK

        # 5. Public GET returns aggregated camelCase items ordered by timestamp ASC, count DESC
        anon_list = await client.get(f"/api/v1/clips/{public_clip.id}/timeline-reactions")
        assert anon_list.status_code == status.HTTP_200_OK
        anon_body = anon_list.json()
        assert anon_body == {
            "clipId": str(public_clip.id),
            "totalCount": 5,
            "items": [
                {"timestampSeconds": 4, "emoji": "😂", "count": 1, "userReacted": False},
                {"timestampSeconds": 12, "emoji": "🔥", "count": 2, "userReacted": False},
                {"timestampSeconds": 12, "emoji": "💀", "count": 1, "userReacted": False},
                {"timestampSeconds": 35, "emoji": "🎯", "count": 1, "userReacted": False},
            ],
        }

        # Authenticated GET sets userReacted accurately for friend_headers
        friend_list = await client.get(
            f"/api/v1/clips/{public_clip.id}/timeline-reactions",
            headers=friend_headers,
        )
        assert friend_list.status_code == status.HTTP_200_OK
        assert friend_list.json()["items"] == [
            {"timestampSeconds": 4, "emoji": "😂", "count": 1, "userReacted": True},
            {"timestampSeconds": 12, "emoji": "🔥", "count": 2, "userReacted": True},
            {"timestampSeconds": 12, "emoji": "💀", "count": 1, "userReacted": False},
            {"timestampSeconds": 35, "emoji": "🎯", "count": 1, "userReacted": False},
        ]

        # 6. Toggle off removes the user's reaction atomically and decrements count
        toggle_off = await client.post(
            f"/api/v1/clips/{public_clip.id}/timeline-reactions",
            headers=friend_headers,
            json={"timestampSeconds": 12, "emoji": "🔥"},
        )
        assert toggle_off.status_code == status.HTTP_200_OK
        assert toggle_off.json() == {
            "active": False,
            "timestampSeconds": 12,
            "emoji": "🔥",
            "count": 1,
        }

        after_toggle = await client.get(
            f"/api/v1/clips/{public_clip.id}/timeline-reactions",
            headers=friend_headers,
        )
        assert after_toggle.status_code == status.HTTP_200_OK
        assert after_toggle.json()["totalCount"] == 4
        fire_bucket = next(
            item
            for item in after_toggle.json()["items"]
            if item["timestampSeconds"] == 12 and item["emoji"] == "🔥"
        )
        assert fire_bucket["count"] == 1
        assert fire_bucket["userReacted"] is False

        # 7. Friends-only clip respects privacy on GET and POST
        stranger_get = await client.get(
            f"/api/v1/clips/{friends_clip.id}/timeline-reactions",
            headers=stranger_headers,
        )
        assert stranger_get.status_code == status.HTTP_403_FORBIDDEN

        friend_post = await client.post(
            f"/api/v1/clips/{friends_clip.id}/timeline-reactions",
            headers=friend_headers,
            json={"timestampSeconds": 10, "emoji": "🔥"},
        )
        assert friend_post.status_code == status.HTTP_200_OK
        assert friend_post.json()["active"] is True

        # 8. Expanded 6 social/gaming emojis are accepted, aggregated, and toggled cleanly
        expanded_emojis = ("🤯", "👏", "👑", "😱", "😭", "💯")
        for idx, emoji in enumerate(expanded_emojis, start=1):
            resp = await client.post(
                f"/api/v1/clips/{friends_clip.id}/timeline-reactions",
                headers=friend_headers,
                json={"timestampSeconds": idx, "emoji": emoji},
            )
            assert resp.status_code == status.HTTP_200_OK
            assert resp.json() == {
                "active": True,
                "timestampSeconds": idx,
                "emoji": emoji,
                "count": 1,
            }

        friends_list = await client.get(
            f"/api/v1/clips/{friends_clip.id}/timeline-reactions",
            headers=friend_headers,
        )
        assert friends_list.status_code == status.HTTP_200_OK
        assert friends_list.json()["totalCount"] == 7
        returned_emojis = {item["emoji"] for item in friends_list.json()["items"]}
        assert set(expanded_emojis).issubset(returned_emojis)

        # Disallowed emoji outside the 10-emoji whitelist still fails with 422
        rejected_emoji = await client.post(
            f"/api/v1/clips/{friends_clip.id}/timeline-reactions",
            headers=friend_headers,
            json={"timestampSeconds": 2, "emoji": "🚀"},
        )
        assert rejected_emoji.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        assert rejected_emoji.json()["error"]["code"] == "VALIDATION_ERROR"
