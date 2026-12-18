"""End-to-end integration tests for GET /api/v1/clips/{clip_id}/download."""

import asyncio
import subprocess
from collections.abc import AsyncGenerator
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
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
from app.models.clip import Clip
from app.models.user import User
from app.routers.clips import get_storage_service
from app.services.clip_watermark_service import (
    WATERMARK_FILTER_COMPLEX,
    WATERMARK_ICON_ASSET_PATH,
    build_watermark_filter_complex,
    compute_watermark_cache_version,
)
from app.services.storage_service import StorageService


class _InMemoryDownloadStore:
    """In-memory backing store for users, clips, friendships, and R2 objects."""

    def __init__(self) -> None:
        self.users: dict[UUID, User] = {}
        self.clips: dict[UUID, Clip] = {}
        self.friend_pairs: set[frozenset[UUID]] = set()
        self.objects: dict[str, bytes] = {}


class _FakeUserRepo:
    def __init__(self, store: _InMemoryDownloadStore, _session: AsyncSession) -> None:
        self._store = store

    async def get_by_id(self, user_id: UUID) -> User | None:
        return self._store.users.get(user_id)


class _FakeClipRepo:
    def __init__(self, store: _InMemoryDownloadStore, _session: AsyncSession) -> None:
        self._store = store

    async def get_by_id(self, clip_id: UUID, *, load_relations: bool = True) -> Clip | None:
        _ = load_relations
        return self._store.clips.get(clip_id)

    async def get_by_slug(self, slug: str) -> Clip | None:
        for clip in self._store.clips.values():
            if clip.slug == slug:
                return clip
        return None

    async def get_by_identifier(self, identifier: str) -> Clip | None:
        try:
            clip_uuid = UUID(identifier)
        except ValueError:
            return await self.get_by_slug(identifier)
        return await self.get_by_id(clip_uuid)

    async def get_user_interaction_clip_ids(
        self,
        _user_id: UUID,
        _clip_ids: list[UUID],
    ) -> tuple[set[UUID], set[UUID]]:
        return set(), set()


class _FakeStorageService:
    """In-memory R2 stand-in supporting object cache checks, file transfer, and streaming."""

    def __init__(self, store: _InMemoryDownloadStore) -> None:
        self._store = store

    def build_public_url(self, object_key: str) -> str:
        return f"https://cdn.clipai.test/{object_key.lstrip('/')}"

    async def object_exists(self, object_key: str) -> bool:
        return object_key in self._store.objects

    async def download_file(self, object_key: str, destination_path: str) -> None:
        await asyncio.to_thread(Path(destination_path).write_bytes, self._store.objects[object_key])

    async def upload_file(
        self,
        source_path: str,
        object_key: str,
        *,
        content_type: str = "video/mp4",
    ) -> None:
        _ = content_type
        self._store.objects[object_key] = await asyncio.to_thread(Path(source_path).read_bytes)

    async def open_download_stream(
        self,
        object_key: str,
    ) -> tuple[int, AsyncGenerator[bytes, None]]:
        payload = self._store.objects[object_key]

        async def _stream() -> AsyncGenerator[bytes, None]:
            yield payload

        return len(payload), _stream()


@pytest.fixture
def clip_download_env(
    test_settings: Settings,
    monkeypatch: pytest.MonkeyPatch,
) -> dict[str, Any]:
    """Build FastAPI app with mocked repositories and R2 storage for download tests."""
    store = _InMemoryDownloadStore()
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
    friend = User(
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
    stranger = User(
        id=uuid4(),
        username="stranger_br",
        email="stranger@clipai.com.br",
        password_hash="hashed",
        display_name="Stranger",
        is_email_verified=True,
        is_active=True,
        is_admin=False,
        is_2fa_enabled=False,
        created_at=now,
        updated_at=now,
    )
    for user in (owner, friend, stranger):
        store.users[user.id] = user
    store.friend_pairs.add(frozenset({owner.id, friend.id}))

    public_clip = Clip(
        id=uuid4(),
        slug="mirage-clutch",
        user_id=owner.id,
        game_id=None,
        title="Clutch na Mirage",
        description=None,
        status="ready",
        privacy="public",
        video_object_key=f"clips/{owner.id}/public/video.mp4",
        thumbnail_object_key=None,
        file_size_bytes=5_000_000,
        duration_seconds=Decimal("28.50"),
        mime_type="video/mp4",
        technical_metadata={},
        views_count=12,
        likes_count=3,
        favorites_count=1,
        author=owner,
        game=None,
        tags=[],
        created_at=now,
        updated_at=now,
    )
    friends_clip = Clip(
        id=uuid4(),
        slug="friends-clutch",
        user_id=owner.id,
        game_id=None,
        title="Clipe só para amigos",
        description=None,
        status="ready",
        privacy="friends",
        video_object_key=f"clips/{owner.id}/friends/video.mp4",
        thumbnail_object_key=None,
        file_size_bytes=5_000_000,
        duration_seconds=Decimal("19.00"),
        mime_type="video/mp4",
        technical_metadata={},
        views_count=4,
        likes_count=1,
        favorites_count=0,
        author=owner,
        game=None,
        tags=[],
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
        duration_seconds=Decimal("10.00"),
        mime_type="video/mp4",
        technical_metadata={},
        views_count=0,
        likes_count=0,
        favorites_count=0,
        author=owner,
        game=None,
        tags=[],
        created_at=now,
        updated_at=now,
    )
    for clip in (public_clip, friends_clip, pending_clip):
        store.clips[clip.id] = clip
        store.objects[clip.video_object_key] = b"original-raw-mp4-stream"

    async def _fake_are_friends(_session: AsyncSession, user_a_id: UUID, user_b_id: UUID) -> bool:
        return frozenset({user_a_id, user_b_id}) in store.friend_pairs

    monkeypatch.setattr(
        "app.core.dependencies.UserRepository",
        lambda session: _FakeUserRepo(store, session),
    )
    monkeypatch.setattr(
        "app.services.clip_watermark_service.ClipRepository",
        lambda session: _FakeClipRepo(store, session),
    )
    monkeypatch.setattr(
        "app.services.clip_watermark_service.are_friends",
        _fake_are_friends,
    )
    monkeypatch.setattr(
        "app.services.clip_service.ClipRepository",
        lambda session: _FakeClipRepo(store, session),
    )

    application = create_app(settings=test_settings)
    fake_session = AsyncMock(spec=AsyncSession)
    fake_storage = _FakeStorageService(store)

    async def _override_get_db() -> AsyncGenerator[AsyncSession, None]:
        yield fake_session

    application.dependency_overrides[get_db] = _override_get_db
    application.dependency_overrides[get_storage_service] = lambda: fake_storage

    def _headers(user: User) -> dict[str, str]:
        return {"Authorization": f"Bearer {create_access_token(user.id, test_settings)}"}

    return {
        "app": application,
        "store": store,
        "public_clip": public_clip,
        "friends_clip": friends_clip,
        "pending_clip": pending_clip,
        "friend_headers": _headers(friend),
        "stranger_headers": _headers(stranger),
    }


async def test_watermarked_download_encodes_caches_preserves_video_url_and_handles_errors(
    clip_download_env: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify FFmpeg overlay execution, R2 cache hit on 2nd request, 404/403, and FFmpeg errors."""
    app = clip_download_env["app"]
    store: _InMemoryDownloadStore = clip_download_env["store"]
    public_clip: Clip = clip_download_env["public_clip"]
    friends_clip: Clip = clip_download_env["friends_clip"]
    pending_clip: Clip = clip_download_env["pending_clip"]
    friend_headers = clip_download_env["friend_headers"]
    stranger_headers = clip_download_env["stranger_headers"]

    ffmpeg_calls: list[tuple[str, ...]] = []

    def _fake_ffmpeg(
        cmd: list[str],
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[bytes]:
        assert kwargs["capture_output"] is True
        assert kwargs["text"] is False
        assert kwargs["check"] is False
        assert kwargs["timeout"] == 120
        ffmpeg_calls.append(tuple(cmd))
        Path(cmd[-1]).write_bytes(b"watermarked-mp4-binary-payload")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", _fake_ffmpeg)

    async with AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://testserver",
    ) as client:
        # 1. Missing and pending_upload clips return 404
        not_found = await client.get(f"/api/v1/clips/{uuid4()}/download")
        assert not_found.status_code == status.HTTP_404_NOT_FOUND
        assert not_found.json()["error"]["code"] == "RESOURCE_NOT_FOUND"

        pending_resp = await client.get(f"/api/v1/clips/{pending_clip.id}/download")
        assert pending_resp.status_code == status.HTTP_404_NOT_FOUND

        # 2. First download triggers FFmpeg overlay, caches in R2, and sends attachment headers
        first_resp = await client.get(f"/api/v1/clips/{public_clip.id}/download")
        assert first_resp.status_code == status.HTTP_200_OK
        assert first_resp.headers["content-type"] == "video/mp4"
        assert (
            first_resp.headers["content-disposition"]
            == f'attachment; filename="clipai-{public_clip.id}.mp4"'
        )
        assert first_resp.headers["content-length"] == str(len(b"watermarked-mp4-binary-payload"))
        assert first_resp.content == b"watermarked-mp4-binary-payload"
        assert len(ffmpeg_calls) == 1
        assert WATERMARK_FILTER_COMPLEX in ffmpeg_calls[0]
        expected_cache_key = StorageService.build_watermarked_video_key(
            public_clip.id,
            version=compute_watermark_cache_version(),
            position="bottom-left",
            variant="full",
            username=None,
        )
        assert expected_cache_key in store.objects
        assert f"watermarked/{public_clip.id}.mp4" not in store.objects
        assert first_resp.headers["cache-control"] == "private, no-cache"
        assert "full-bottom-left-none" in first_resp.headers["etag"]

        # 3. Second download reuses R2 cache without invoking FFmpeg again
        second_resp = await client.get(f"/api/v1/clips/{public_clip.id}/download")
        assert second_resp.status_code == status.HTTP_200_OK
        assert second_resp.content == b"watermarked-mp4-binary-payload"
        assert second_resp.headers["etag"] == first_resp.headers["etag"]
        assert len(ffmpeg_calls) == 1

        # 3b. Query params: all 9 grid positions, icon variant, and include_username
        extra_positions = (
            "top-left",
            "top-center",
            "top-right",
            "middle-left",
            "center",
            "middle-right",
            "bottom-center",
            "bottom-right",
        )
        grid_etags: set[str] = {first_resp.headers["etag"]}
        for pos in extra_positions:
            pos_resp = await client.get(
                f"/api/v1/clips/{public_clip.id}/download",
                params={"position": pos},
            )
            assert pos_resp.status_code == status.HTTP_200_OK
            assert build_watermark_filter_complex(pos) in ffmpeg_calls[-1]
            assert f"full-{pos}-none" in pos_resp.headers["etag"]
            grid_etags.add(pos_resp.headers["etag"])
        assert len(grid_etags) == 9

        icon_resp = await client.get(
            f"/api/v1/clips/{public_clip.id}/download",
            params={"variant": "icon", "position": "top-left"},
        )
        assert icon_resp.status_code == status.HTTP_200_OK
        assert str(WATERMARK_ICON_ASSET_PATH) in ffmpeg_calls[-1]
        assert "icon-top-left-none" in icon_resp.headers["etag"]
        icon_cache_key = StorageService.build_watermarked_video_key(
            public_clip.id,
            version=compute_watermark_cache_version(WATERMARK_ICON_ASSET_PATH),
            position="top-left",
            variant="icon",
            username=None,
        )
        assert icon_cache_key in store.objects

        user_resp = await client.get(
            f"/api/v1/clips/{public_clip.id}/download",
            params={"include_username": "true", "position": "bottom-right"},
        )
        assert user_resp.status_code == status.HTTP_200_OK
        assert build_watermark_filter_complex("bottom-right", stacked=True) in ffmpeg_calls[-1]
        assert "full-bottom-right-fallen_br" in user_resp.headers["etag"]
        assert user_resp.headers["etag"] != first_resp.headers["etag"]
        user_cache_key = StorageService.build_watermarked_video_key(
            public_clip.id,
            version=compute_watermark_cache_version(),
            position="bottom-right",
            variant="full",
            username="fallen_br",
        )
        assert user_cache_key in store.objects

        icon_user_resp = await client.get(
            f"/api/v1/clips/{public_clip.id}/download",
            params={"variant": "icon", "include_username": "true", "position": "bottom-center"},
        )
        assert icon_user_resp.status_code == status.HTTP_200_OK
        assert build_watermark_filter_complex("bottom-center", stacked=True) in ffmpeg_calls[-1]
        assert "icon-bottom-center-fallen_br" in icon_user_resp.headers["etag"]

        # 3c. Invalid position or variant query params return 422 VALIDATION_ERROR
        bad_pos = await client.get(
            f"/api/v1/clips/{public_clip.id}/download",
            params={"position": "diagonal"},
        )
        assert bad_pos.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        assert bad_pos.json()["error"]["code"] == "VALIDATION_ERROR"

        bad_variant = await client.get(
            f"/api/v1/clips/{public_clip.id}/download",
            params={"variant": "mini"},
        )
        assert bad_variant.status_code == status.HTTP_422_UNPROCESSABLE_CONTENT
        assert bad_variant.json()["error"]["code"] == "VALIDATION_ERROR"

        # 4. Original clip detail video_url remains untouched (no duplicate watermark in web player)
        detail_resp = await client.get(f"/api/v1/clips/{public_clip.id}")
        assert detail_resp.status_code == status.HTTP_200_OK
        assert detail_resp.json()["video_url"] == (
            f"https://cdn.clipai.test/{public_clip.video_object_key}"
        )

        # 5. Friends-only clip respects privacy (403 for stranger, 200 for accepted friend)
        calls_before_friend = len(ffmpeg_calls)
        stranger_resp = await client.get(
            f"/api/v1/clips/{friends_clip.id}/download",
            headers=stranger_headers,
        )
        assert stranger_resp.status_code == status.HTTP_403_FORBIDDEN

        friend_resp = await client.get(
            f"/api/v1/clips/{friends_clip.id}/download",
            headers=friend_headers,
        )
        assert friend_resp.status_code == status.HTTP_200_OK
        assert (
            friend_resp.headers["content-disposition"]
            == f'attachment; filename="clipai-{friends_clip.id}.mp4"'
        )
        assert len(ffmpeg_calls) == calls_before_friend + 1

        # 6. FFmpeg process failure maps cleanly to 502 WATERMARK_PROCESSING_FAILED
        store.objects.pop(expected_cache_key, None)

        def _broken_ffmpeg(
            cmd: list[str],
            **_kwargs: Any,
        ) -> subprocess.CompletedProcess[bytes]:
            return subprocess.CompletedProcess(
                args=cmd,
                returncode=1,
                stdout=b"",
                stderr=b"encoder failure",
            )

        monkeypatch.setattr(subprocess, "run", _broken_ffmpeg)
        failed_resp = await client.get(f"/api/v1/clips/{public_clip.id}/download")
        assert failed_resp.status_code == status.HTTP_502_BAD_GATEWAY
        assert failed_resp.json()["error"]["code"] == "WATERMARK_PROCESSING_FAILED"

        # 7. Missing ffmpeg binary maps cleanly to 503 WATERMARK_PROCESSING_UNAVAILABLE
        monkeypatch.setattr(
            subprocess,
            "run",
            MagicMock(side_effect=FileNotFoundError("ffmpeg missing")),
        )
        unavail_resp = await client.get(f"/api/v1/clips/{public_clip.id}/download")
        assert unavail_resp.status_code == status.HTTP_503_SERVICE_UNAVAILABLE
        assert unavail_resp.json()["error"]["code"] == "WATERMARK_PROCESSING_UNAVAILABLE"
