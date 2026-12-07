"""Unit tests for TelemetryRepository.list_recent_viewed_clips_by_viewer and BotService."""

from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.models.clip import Clip, Tag
from app.models.game import Game
from app.models.user import User
from app.repositories.telemetry_repository import TelemetryRepository
from app.services.bot_service import BotService
from app.services.storage_service import StorageService


def _make_user(*, discord_id: str | None = "123456789012345678", is_active: bool = True) -> User:
    now = datetime.now(UTC)
    return User(
        id=uuid4(),
        username="fallen_br",
        email="fallen@clipai.com.br",
        password_hash="hashed",
        display_name="FalleN",
        avatar_source="none",
        discord_id=discord_id,
        discord_username="fallen_disc",
        is_email_verified=True,
        is_active=is_active,
        is_2fa_enabled=False,
        created_at=now,
        updated_at=now,
    )


def _make_clip(owner: User) -> Clip:
    now = datetime.now(UTC)
    clip_id = uuid4()
    return Clip(
        id=clip_id,
        slug="slug1234567",
        user_id=owner.id,
        game_id=None,
        title="Clutch 1v4",
        description="Round decisivo",
        status="ready",
        privacy="public",
        video_object_key=f"clips/{owner.id}/{clip_id}/video.mp4",
        thumbnail_object_key=f"clips/{owner.id}/{clip_id}/thumb.webp",
        file_size_bytes=5_000_000,
        duration_seconds=Decimal("30.00"),
        mime_type="video/mp4",
        technical_metadata={"codec": "h264", "container": "mp4"},
        views_count=10,
        likes_count=2,
        favorites_count=1,
        author=owner,
        game=Game(id=uuid4(), name="CS2", slug="cs2"),
        tags=[Tag(id=uuid4(), name="clutch", slug="clutch")],
        created_at=now,
        updated_at=now,
    )


async def test_telemetry_repo_list_recent_viewed_clips_sql_and_unpack() -> None:
    """Verify PostgreSQL query aggregates distinct clips by MAX(updated_at) DESC."""
    session = AsyncMock(spec=AsyncSession)
    repo = TelemetryRepository(session)
    owner = _make_user()
    clip = _make_clip(owner)
    watched_at = datetime.now(UTC)

    res = MagicMock()
    res.all.return_value = [(clip, watched_at)]
    session.execute.return_value = res

    rows = await repo.list_recent_viewed_clips_by_viewer(owner.id, limit=5)
    assert rows == [(clip, watched_at)]

    compiled = str(session.execute.call_args[0][0].compile(dialect=postgresql.dialect()))
    assert "clip_watch_sessions" in compiled
    assert "max(clip_watch_sessions.updated_at)" in compiled
    assert "GROUP BY" in compiled
    assert "clips.status =" in compiled
    assert "ORDER BY" in compiled
    assert "LIMIT" in compiled


async def test_bot_service_recent_views_happy_path_and_404_guards() -> None:
    """Verify BotService resolves discord_id, maps items, and rejects unlinked/inactive users."""
    session = AsyncMock(spec=AsyncSession)
    storage = MagicMock(spec=StorageService)
    storage.build_public_url.side_effect = lambda key: f"https://cdn.clipai.test/{key}"

    service = BotService(session=session, storage_service=storage)
    service._user_repo = AsyncMock()
    service._telemetry_repo = AsyncMock()

    user = _make_user(discord_id="987654321")
    clip = _make_clip(user)
    watched_at = datetime.now(UTC)

    service._user_repo.get_by_discord_id.return_value = user
    service._telemetry_repo.list_recent_viewed_clips_by_viewer.return_value = [(clip, watched_at)]

    response = await service.get_recent_views_by_discord_id(" 987654321 ", limit=5)
    service._user_repo.get_by_discord_id.assert_awaited_once_with("987654321")
    service._telemetry_repo.list_recent_viewed_clips_by_viewer.assert_awaited_once_with(
        user.id,
        limit=5,
    )
    assert response.discord_id == "987654321"
    assert response.user.id == user.id
    assert response.total == 1
    assert response.items[0].id == clip.id
    assert response.items[0].watched_at == watched_at
    assert response.items[0].video_url == f"https://cdn.clipai.test/{clip.video_object_key}"

    service._user_repo.get_by_discord_id.return_value = None
    with pytest.raises(AppError) as missing_exc:
        await service.get_recent_views_by_discord_id("000000")
    assert missing_exc.value.status_code == 404
    assert missing_exc.value.code == "RESOURCE_NOT_FOUND"

    service._user_repo.get_by_discord_id.return_value = _make_user(
        discord_id="987654321",
        is_active=False,
    )
    with pytest.raises(AppError) as inactive_exc:
        await service.get_recent_views_by_discord_id("987654321")
    assert inactive_exc.value.status_code == 404
    assert inactive_exc.value.code == "RESOURCE_NOT_FOUND"
