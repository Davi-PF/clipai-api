"""Unit tests for clip timeline reactions schemas, repository, and service."""

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.models.clip import Clip
from app.models.user import User
from app.repositories.timeline_reaction_repository import (
    TimelineReactionBucket,
    TimelineReactionRepository,
)
from app.schemas.timeline_reaction import (
    ALLOWED_TIMELINE_EMOJIS,
    ClipTimelineReactionBucketResponse,
    ClipTimelineReactionsListResponse,
    ClipTimelineReactionToggleRequest,
    ClipTimelineReactionToggleResponse,
)
from app.services.timeline_reaction_service import TimelineReactionService


def _make_user(username: str = "fallen_br") -> User:
    now = datetime.now(UTC)
    return User(
        id=uuid4(),
        username=username,
        email=f"{username}@clipai.com.br",
        password_hash="hashed",
        display_name=username,
        is_email_verified=True,
        is_active=True,
        is_admin=False,
        is_2fa_enabled=False,
        created_at=now,
        updated_at=now,
    )


def _make_clip(
    owner: User,
    *,
    status: str = "ready",
    privacy: str = "public",
    duration_seconds: Decimal = Decimal("34.20"),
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
        thumbnail_object_key=None,
        file_size_bytes=5_000_000,
        duration_seconds=duration_seconds,
        mime_type="video/mp4",
        technical_metadata={},
        views_count=10,
        likes_count=2,
        favorites_count=1,
        created_at=now,
        updated_at=now,
    )


def test_timeline_reaction_schemas_validation_and_camel_case_serialization() -> None:
    """Validate allowed emojis, non-negative timestamps, and camelCase response aliases."""
    expected_emojis = ("🔥", "💀", "😂", "🎯", "🤯", "👏", "👑", "😱", "😭", "💯")
    assert expected_emojis == ALLOWED_TIMELINE_EMOJIS
    assert len(ALLOWED_TIMELINE_EMOJIS) == 10

    for emoji in expected_emojis:
        parsed = ClipTimelineReactionToggleRequest.model_validate(
            {"timestampSeconds": 0, "emoji": emoji}
        )
        assert parsed.timestamp_seconds == 0
        assert parsed.emoji == emoji

    for invalid_payload in (
        {"timestampSeconds": -1, "emoji": "🔥"},
        {"timestampSeconds": 5, "emoji": "👍"},
        {"timestampSeconds": 5, "emoji": "🚀"},
        {"timestampSeconds": 5, "emoji": "fire"},
        {"timestampSeconds": 5, "emoji": ""},
        {"timestampSeconds": 1.5, "emoji": "🎯"},
    ):
        with pytest.raises(ValidationError):
            ClipTimelineReactionToggleRequest.model_validate(invalid_payload)

    clip_id = uuid4()
    list_resp = ClipTimelineReactionsListResponse(
        clip_id=clip_id,
        total_count=5,
        items=[
            ClipTimelineReactionBucketResponse(
                timestamp_seconds=12,
                emoji="🔥",
                count=5,
                user_reacted=True,
            )
        ],
    )
    list_dump = list_resp.model_dump(by_alias=True)
    assert set(list_dump.keys()) == {"clipId", "totalCount", "items"}
    assert list_dump["clipId"] == clip_id
    assert list_dump["totalCount"] == 5
    assert list_dump["items"][0] == {
        "timestampSeconds": 12,
        "emoji": "🔥",
        "count": 5,
        "userReacted": True,
    }

    toggle_resp = ClipTimelineReactionToggleResponse(
        active=True,
        timestamp_seconds=12,
        emoji="🔥",
        count=6,
    )
    assert toggle_resp.model_dump(by_alias=True) == {
        "active": True,
        "timestampSeconds": 12,
        "emoji": "🔥",
        "count": 6,
    }


async def test_timeline_reaction_repository_aggregation_and_atomic_toggle() -> None:
    """Verify repository aggregation query and atomic delete/insert toggle without commit."""
    session = AsyncMock(spec=AsyncSession)
    repo = TimelineReactionRepository(session)
    clip_id = uuid4()
    user_id = uuid4()

    # list_aggregated (anonymous + authenticated)
    anon_rows = MagicMock()
    anon_rows.all.return_value = [(4, "🔥", 3, False), (12, "💀", 2, False)]
    auth_rows = MagicMock()
    auth_rows.all.return_value = [(4, "🔥", 3, True), (12, "💀", 2, False)]
    session.execute.side_effect = [anon_rows, auth_rows]

    anon_buckets = await repo.list_aggregated(clip_id, current_user_id=None)
    assert anon_buckets == [
        TimelineReactionBucket(timestamp_seconds=4, emoji="🔥", count=3, user_reacted=False),
        TimelineReactionBucket(timestamp_seconds=12, emoji="💀", count=2, user_reacted=False),
    ]

    auth_buckets = await repo.list_aggregated(clip_id, current_user_id=user_id)
    assert auth_buckets[0].user_reacted is True
    assert auth_buckets[1].user_reacted is False

    # toggle_reaction: not present -> inserts (active=True)
    not_deleted = MagicMock()
    not_deleted.scalar_one_or_none.return_value = None
    inserted = MagicMock()
    count_after_add = MagicMock()
    count_after_add.scalar_one.return_value = 4
    session.execute.side_effect = [not_deleted, inserted, count_after_add]

    active_add, count_add = await repo.toggle_reaction(
        clip_id=clip_id,
        user_id=user_id,
        timestamp_seconds=12,
        emoji="🔥",
    )
    assert active_add is True
    assert count_add == 4

    # toggle_reaction: already present -> deletes (active=False)
    deleted = MagicMock()
    deleted.scalar_one_or_none.return_value = uuid4()
    count_after_del = MagicMock()
    count_after_del.scalar_one.return_value = 3
    session.execute.side_effect = [deleted, count_after_del]

    active_del, count_del = await repo.toggle_reaction(
        clip_id=clip_id,
        user_id=user_id,
        timestamp_seconds=12,
        emoji="🔥",
    )
    assert active_del is False
    assert count_del == 3
    assert session.flush.await_count == 2
    session.commit.assert_not_awaited()


async def test_timeline_reaction_service_guards_duration_toggle_and_listing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Enforce 404, privacy, ceil(duration_seconds) 422 guard, atomic toggle, and listing."""
    session = AsyncMock(spec=AsyncSession)
    service = TimelineReactionService(session)
    service._clip_repo = AsyncMock()
    service._reaction_repo = AsyncMock()

    owner = _make_user("owner")
    viewer = _make_user("viewer")
    clip = _make_clip(owner, duration_seconds=Decimal("34.20"))
    valid_payload = ClipTimelineReactionToggleRequest(timestampSeconds=12, emoji="🔥")

    # 1. Missing or non-ready clip -> 404
    service._clip_repo.get_by_id.return_value = None
    with pytest.raises(AppError) as missing_list_exc:
        await service.list_reactions(clip.id, current_user=None)
    assert missing_list_exc.value.status_code == 404
    assert missing_list_exc.value.code == "RESOURCE_NOT_FOUND"

    service._clip_repo.get_by_id.return_value = _make_clip(owner, status="pending_upload")
    with pytest.raises(AppError) as pending_toggle_exc:
        await service.toggle_reaction(clip.id, valid_payload, current_user=viewer)
    assert pending_toggle_exc.value.status_code == 404

    # 2. Friends-only clip blocks non-friends (403) and allows accepted friends
    friends_clip = _make_clip(owner, privacy="friends")
    service._clip_repo.get_by_id.return_value = friends_clip
    monkeypatch.setattr(
        "app.services.timeline_reaction_service.are_friends",
        AsyncMock(return_value=False),
    )
    with pytest.raises(AppError) as forbidden_exc:
        await service.list_reactions(friends_clip.id, current_user=viewer)
    assert forbidden_exc.value.status_code == 403

    monkeypatch.setattr(
        "app.services.timeline_reaction_service.are_friends",
        AsyncMock(return_value=True),
    )
    service._reaction_repo.list_aggregated.return_value = []
    empty_resp = await service.list_reactions(friends_clip.id, current_user=viewer)
    assert empty_resp.total_count == 0
    assert empty_resp.items == []

    # 3. Duration guard: ceil(34.20) == 35 -> 36 rejected with 422, 35 accepted
    service._clip_repo.get_by_id.return_value = clip
    too_late_payload = ClipTimelineReactionToggleRequest(timestampSeconds=36, emoji="🎯")
    with pytest.raises(AppError) as duration_exc:
        await service.toggle_reaction(clip.id, too_late_payload, current_user=viewer)
    assert duration_exc.value.status_code == 422
    assert duration_exc.value.code == "VALIDATION_ERROR"
    assert duration_exc.value.details[0].field == "timestampSeconds"

    boundary_payload = ClipTimelineReactionToggleRequest(timestampSeconds=35, emoji="🎯")
    service._reaction_repo.toggle_reaction.return_value = (True, 1)
    boundary_resp = await service.toggle_reaction(clip.id, boundary_payload, current_user=viewer)
    assert boundary_resp.active is True
    assert boundary_resp.timestamp_seconds == 35
    assert boundary_resp.count == 1
    session.commit.assert_awaited_once()

    # 4. Clip without known duration skips upper bound check
    no_duration_clip = MagicMock(
        spec=Clip,
        id=clip.id,
        user_id=owner.id,
        status="ready",
        privacy="public",
        duration_seconds=None,
    )
    service._clip_repo.get_by_id.return_value = no_duration_clip
    service._reaction_repo.toggle_reaction.return_value = (False, 0)
    removed_resp = await service.toggle_reaction(clip.id, too_late_payload, current_user=viewer)
    assert removed_resp.active is False
    assert removed_resp.count == 0

    # 5. Aggregated listing sums totalCount and propagates userReacted (including expanded emojis)
    service._clip_repo.get_by_id.return_value = clip
    service._reaction_repo.list_aggregated.return_value = [
        TimelineReactionBucket(timestamp_seconds=5, emoji="🤯", count=2, user_reacted=False),
        TimelineReactionBucket(timestamp_seconds=12, emoji="🔥", count=5, user_reacted=True),
        TimelineReactionBucket(timestamp_seconds=12, emoji="💯", count=1, user_reacted=False),
    ]
    listed = await service.list_reactions(clip.id, current_user=viewer)
    assert listed.clip_id == clip.id
    assert listed.total_count == 8
    assert len(listed.items) == 3
    assert listed.items[0].emoji == "🤯"
    assert listed.items[1].timestamp_seconds == 12
    assert listed.items[1].user_reacted is True
    assert listed.items[2].emoji == "💯"
