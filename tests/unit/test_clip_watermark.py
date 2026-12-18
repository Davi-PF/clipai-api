"""Unit tests for watermark PNG assets, StorageService cache helpers, and ClipWatermarkService."""

import asyncio
import io
import struct
import subprocess
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock
from uuid import uuid4

import pytest
from botocore.exceptions import BotoCoreError, ClientError
from PIL import Image
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings
from app.core.exceptions import AppError
from app.models.clip import Clip
from app.models.user import User
from app.services.clip_watermark_service import (
    OVERLAY_COORDS_BY_POSITION,
    WATERMARK_ASSET_PATH,
    WATERMARK_FILTER_COMPLEX,
    WATERMARK_FONT_PATH,
    WATERMARK_ICON_ASSET_PATH,
    ClipWatermarkService,
    WatermarkPosition,
    _ClipWatermarkLockRegistry,
    build_watermark_filter_complex,
    compose_watermark_with_username,
    compute_watermark_cache_version,
)
from app.services.storage_service import WATERMARKED_VIDEO_CACHE_VERSION, StorageService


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
    mime_type: str = "video/mp4",
    attach_author: bool = True,
) -> Clip:
    now = datetime.now(UTC)
    clip_id = uuid4()
    ext = "webm" if mime_type == "video/webm" else "mp4"
    return Clip(
        id=clip_id,
        slug=f"slug-{clip_id.hex[:8]}",
        user_id=owner.id,
        game_id=None,
        title="Clutch 1v4 na Mirage",
        description=None,
        status=status,
        privacy=privacy,
        video_object_key=f"clips/{owner.id}/{clip_id}/video.{ext}",
        thumbnail_object_key=None,
        file_size_bytes=5_000_000,
        duration_seconds=Decimal("30.00"),
        mime_type=mime_type,
        technical_metadata={},
        views_count=10,
        likes_count=2,
        favorites_count=1,
        author=owner if attach_author else None,
        created_at=now,
        updated_at=now,
    )


def test_watermark_png_assets_subtle_opacity_variants_and_username_composition(
    tmp_path: Path,
) -> None:
    """Verify full/icon PNGs have ~40% subtle alpha and Pillow composes @username."""
    assert WATERMARK_ASSET_PATH.is_file()
    assert WATERMARK_ICON_ASSET_PATH.is_file()
    assert WATERMARK_FONT_PATH.is_file()

    for asset_path, expect_wide in (
        (WATERMARK_ASSET_PATH, True),
        (WATERMARK_ICON_ASSET_PATH, False),
    ):
        raw = asset_path.read_bytes()
        assert raw[:8] == b"\x89PNG\r\n\x1a\n"
        assert raw[12:16] == b"IHDR"
        width, height, bit_depth, color_type = struct.unpack(">IIBB", raw[16:26])
        assert height >= 160
        assert bit_depth == 8
        assert color_type == 6  # RGBA with alpha transparency
        if expect_wide:
            assert width > height * 2
        else:
            assert abs(width - height) <= 10

        with Image.open(asset_path) as img:
            rgba = img.convert("RGBA")
            min_alpha, max_alpha = rgba.getchannel("A").getextrema()
            assert min_alpha == 0
            assert 90 <= max_alpha <= 115  # ~40% subtle opacity (102/255)

        version = compute_watermark_cache_version(asset_path)
        assert version.startswith(f"{WATERMARKED_VIDEO_CACHE_VERSION}-")
        assert len(version) == len(WATERMARKED_VIDEO_CACHE_VERSION) + 1 + 8

    # Full and icon assets produce distinct content hashes
    assert compute_watermark_cache_version(WATERMARK_ASSET_PATH) != compute_watermark_cache_version(
        WATERMARK_ICON_ASSET_PATH
    )

    # Pillow composition stacks '@username' below the watermark aligned by grid column (L/C/R)
    composed_left = tmp_path / "composed-full-left.png"
    compose_watermark_with_username(
        WATERMARK_ASSET_PATH,
        "@fallen_br",
        composed_left,
        position="bottom-left",
    )
    composed_center = tmp_path / "composed-full-center.png"
    compose_watermark_with_username(
        WATERMARK_ASSET_PATH,
        "@fallen_br",
        composed_center,
        position="center",
    )
    composed_right = tmp_path / "composed-full-right.png"
    compose_watermark_with_username(
        WATERMARK_ASSET_PATH,
        "@fallen_br",
        composed_right,
        position="bottom-right",
    )
    with (
        Image.open(WATERMARK_ASSET_PATH) as base_img,
        Image.open(composed_left) as left_img,
        Image.open(composed_center) as center_img,
        Image.open(composed_right) as right_img,
    ):
        assert left_img.mode == "RGBA"
        assert left_img.height > base_img.height
        assert left_img.width == base_img.width
        assert center_img.size == left_img.size
        assert right_img.size == left_img.size
        _, max_alpha = left_img.getchannel("A").getextrema()
        assert 90 <= max_alpha <= 115

        left_bottom_bbox = left_img.crop(
            (0, base_img.height, left_img.width, left_img.height)
        ).getbbox()
        center_bottom_bbox = center_img.crop(
            (0, base_img.height, center_img.width, center_img.height)
        ).getbbox()
        right_bottom_bbox = right_img.crop(
            (0, base_img.height, right_img.width, right_img.height)
        ).getbbox()
        assert left_bottom_bbox is not None
        assert center_bottom_bbox is not None
        assert right_bottom_bbox is not None
        assert left_bottom_bbox[0] < center_bottom_bbox[0] < right_bottom_bbox[0]
        assert left_bottom_bbox[2] < center_bottom_bbox[2] < right_bottom_bbox[2]

    # Icon variant with wider '@username' aligns the icon left, center, or right by grid column
    composed_icon_left = tmp_path / "composed-icon-left.png"
    compose_watermark_with_username(
        WATERMARK_ICON_ASSET_PATH,
        "@fallen_br",
        composed_icon_left,
        position="middle-left",
    )
    composed_icon_center = tmp_path / "composed-icon-center.png"
    compose_watermark_with_username(
        WATERMARK_ICON_ASSET_PATH,
        "@fallen_br",
        composed_icon_center,
        position="top-center",
    )
    composed_icon_right = tmp_path / "composed-icon-right.png"
    compose_watermark_with_username(
        WATERMARK_ICON_ASSET_PATH,
        "@fallen_br",
        composed_icon_right,
        position="middle-right",
        font_path=tmp_path / "missing-font.ttf",
    )
    with (
        Image.open(WATERMARK_ICON_ASSET_PATH) as icon_img,
        Image.open(composed_icon_left) as icon_left_img,
        Image.open(composed_icon_center) as icon_center_img,
        Image.open(composed_icon_right) as icon_right_img,
    ):
        assert icon_left_img.height > icon_img.height
        assert icon_center_img.height > icon_img.height
        assert icon_right_img.height > icon_img.height
        icon_left_top = icon_left_img.crop((0, 0, icon_left_img.width, icon_img.height)).getbbox()
        icon_center_top = icon_center_img.crop(
            (0, 0, icon_center_img.width, icon_img.height)
        ).getbbox()
        icon_right_top = icon_right_img.crop(
            (0, 0, icon_right_img.width, icon_img.height)
        ).getbbox()
        assert icon_left_top is not None
        assert icon_center_top is not None
        assert icon_right_top is not None
        assert icon_left_top[0] < icon_center_top[0] < icon_right_top[0]
        assert icon_right_top[2] >= icon_right_img.width - 10


async def test_storage_service_watermarked_cache_and_streaming_helpers(
    test_settings: Settings,
    tmp_path: Path,
) -> None:
    """Verify R2 versioned cache key, object_exists, download_file, upload_file, and streaming."""
    s3_mock = MagicMock()
    storage = StorageService(settings=test_settings, s3_client=s3_mock)
    clip_id = uuid4()
    cache_key = StorageService.build_watermarked_video_key(clip_id)
    assert cache_key == (
        f"watermarked/{WATERMARKED_VIDEO_CACHE_VERSION}/full/bottom-left/none/{clip_id}.mp4"
    )
    custom_key = StorageService.build_watermarked_video_key(
        clip_id,
        version="v3-deadbeef",
        position="top-right",
        variant="icon",
        username="@FalleN_BR",
    )
    assert custom_key == f"watermarked/v3-deadbeef/icon/top-right/fallen_br/{clip_id}.mp4"
    assert StorageService.sanitize_cache_segment("@@@") == "none"

    # object_exists -> True, False on 404, 503 on non-404 ClientError and BotoCoreError
    s3_mock.head_object.return_value = {"ContentLength": 123}
    assert await storage.object_exists(cache_key) is True

    s3_mock.head_object.side_effect = ClientError(
        {
            "Error": {"Code": "404", "Message": "Not Found"},
            "ResponseMetadata": {"HTTPStatusCode": 404},
        },
        "HeadObject",
    )
    assert await storage.object_exists(cache_key) is False

    s3_mock.head_object.side_effect = ClientError(
        {"Error": {"Code": "InternalError"}, "ResponseMetadata": {"HTTPStatusCode": 500}},
        "HeadObject",
    )
    with pytest.raises(AppError) as head_err:
        await storage.object_exists(cache_key)
    assert head_err.value.status_code == 503
    assert head_err.value.code == "STORAGE_UNAVAILABLE"

    s3_mock.head_object.side_effect = BotoCoreError()
    with pytest.raises(AppError) as botocore_err:
        await storage.object_exists(cache_key)
    assert botocore_err.value.status_code == 503

    # download_file success + failure
    dst = tmp_path / "src.mp4"
    s3_mock.download_file.return_value = None
    await storage.download_file("clips/u/c/video.mp4", str(dst))
    s3_mock.download_file.assert_called_once_with(
        test_settings.r2_bucket_name,
        "clips/u/c/video.mp4",
        str(dst),
    )

    s3_mock.download_file.side_effect = BotoCoreError()
    with pytest.raises(AppError) as dl_err:
        await storage.download_file("clips/u/c/video.mp4", str(dst))
    assert dl_err.value.status_code == 502

    # upload_file success + failure
    src = tmp_path / "out.mp4"
    src.write_bytes(b"watermarked-bytes")
    s3_mock.upload_file.return_value = None
    await storage.upload_file(str(src), cache_key, content_type="video/mp4")
    s3_mock.upload_file.assert_called_once_with(
        str(src),
        test_settings.r2_bucket_name,
        cache_key,
        ExtraArgs={"ContentType": "video/mp4"},
    )

    s3_mock.upload_file.side_effect = BotoCoreError()
    with pytest.raises(AppError) as ul_err:
        await storage.upload_file(str(src), cache_key)
    assert ul_err.value.status_code == 502

    # open_download_stream yields chunks, closes body, and maps errors to 502
    body = io.BytesIO(b"chunk-one-chunk-two")
    s3_mock.get_object.return_value = {"ContentLength": 19, "Body": body}
    content_length, stream = await storage.open_download_stream(cache_key, chunk_size=9)
    assert content_length == 19
    collected = bytearray()
    async for piece in stream:
        collected.extend(piece)
    assert bytes(collected) == b"chunk-one-chunk-two"
    assert body.closed is True

    s3_mock.get_object.side_effect = BotoCoreError()
    with pytest.raises(AppError) as stream_err:
        await storage.open_download_stream(cache_key)
    assert stream_err.value.status_code == 502


async def test_clip_watermark_service_positions_variants_username_concurrency_and_errors(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Verify 4 corner positions, full/icon variants, @username overlay, locking, and errors."""
    session = AsyncMock(spec=AsyncSession)
    storage = MagicMock(spec=StorageService)
    locks = _ClipWatermarkLockRegistry()
    service = ClipWatermarkService(session=session, storage_service=storage, lock_registry=locks)
    service._clip_repo = AsyncMock()

    owner = _make_user("owner_br")
    viewer = _make_user("viewer_br")
    clip = _make_clip(owner, mime_type="video/webm")

    # 1. Missing and non-ready clip -> 404
    service._clip_repo.get_by_id.return_value = None
    with pytest.raises(AppError) as missing_exc:
        await service.prepare_download(clip.id, current_user=None)
    assert missing_exc.value.status_code == 404

    service._clip_repo.get_by_id.return_value = _make_clip(owner, status="pending_upload")
    with pytest.raises(AppError) as pending_exc:
        await service.prepare_download(clip.id, current_user=viewer)
    assert pending_exc.value.status_code == 404

    # 2. Friends-only clip blocks non-friend with 403
    friends_clip = _make_clip(owner, privacy="friends")
    service._clip_repo.get_by_id.return_value = friends_clip
    monkeypatch.setattr(
        "app.services.clip_watermark_service.are_friends",
        AsyncMock(return_value=False),
    )
    with pytest.raises(AppError) as forbidden_exc:
        await service.prepare_download(friends_clip.id, current_user=viewer)
    assert forbidden_exc.value.status_code == 403

    # 3. Cache miss -> FFmpeg runs once under concurrent requests; next request hits cache
    service._clip_repo.get_by_id.return_value = clip
    cached_store: dict[str, bytes] = {}
    captured_commands: list[tuple[str, ...]] = []
    captured_overlay_paths: list[str] = []

    async def _fake_exists(key: str) -> bool:
        return key in cached_store

    async def _fake_download(_key: str, dst: str) -> None:
        await asyncio.to_thread(Path(dst).write_bytes, b"raw-source-video")

    async def _fake_upload(src: str, key: str, *, content_type: str = "video/mp4") -> None:
        assert content_type == "video/mp4"
        cached_store[key] = await asyncio.to_thread(Path(src).read_bytes)

    async def _fake_open_stream(key: str) -> tuple[int, Any]:
        payload = cached_store[key]

        async def _gen() -> Any:
            yield payload

        return len(payload), _gen()

    storage.object_exists = AsyncMock(side_effect=_fake_exists)
    storage.download_file = AsyncMock(side_effect=_fake_download)
    storage.upload_file = AsyncMock(side_effect=_fake_upload)
    storage.open_download_stream = AsyncMock(side_effect=_fake_open_stream)

    def _fake_subprocess_run(
        cmd: list[str],
        **kwargs: Any,
    ) -> subprocess.CompletedProcess[bytes]:
        assert kwargs["capture_output"] is True
        assert kwargs["text"] is False
        assert kwargs["check"] is False
        assert kwargs["timeout"] == 120
        assert "shell" not in kwargs
        captured_commands.append(tuple(cmd))
        overlay_input = cmd[5]
        captured_overlay_paths.append(overlay_input)
        assert Path(overlay_input).is_file()
        time.sleep(0.02)
        Path(cmd[-1]).write_bytes(b"watermarked-mp4-data")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", _fake_subprocess_run)

    res_a, res_b = await asyncio.gather(
        service.prepare_download(clip.id, current_user=None),
        service.prepare_download(clip.id, current_user=viewer),
    )
    assert len(captured_commands) == 1
    cmd = captured_commands[0]
    assert cmd[0] == "ffmpeg"
    assert "-filter_complex" in cmd
    assert WATERMARK_FILTER_COMPLEX in cmd
    assert "libx264" in cmd
    assert "+faststart" in cmd
    assert res_a.filename == f"clipai-{clip.id}.mp4"
    assert res_a.content_type == "video/mp4"
    assert res_a.etag == res_b.etag
    assert "full-bottom-left-none" in res_a.etag
    assert res_b.content_length == len(b"watermarked-mp4-data")
    assert not locks._locks

    # Third call reuses cache immediately without invoking FFmpeg again
    res_c = await service.prepare_download(clip.id, current_user=None)
    assert len(captured_commands) == 1
    chunks = [chunk async for chunk in res_c.stream]
    assert b"".join(chunks) == b"watermarked-mp4-data"

    # 4. All 9 grid positions produce exact overlay coordinates and distinct cache keys & ETags
    expected_grid_coords: dict[WatermarkPosition, str] = {
        "top-left": "x=W*0.025:y=W*0.025",
        "top-center": "x=(W-w)/2:y=W*0.025",
        "top-right": "x=W-w-W*0.025:y=W*0.025",
        "middle-left": "x=W*0.025:y=(H-h)/2",
        "center": "x=(W-w)/2:y=(H-h)/2",
        "middle-right": "x=W-w-W*0.025:y=(H-h)/2",
        "bottom-left": "x=W*0.025:y=H-h-W*0.025",
        "bottom-center": "x=(W-w)/2:y=H-h-W*0.025",
        "bottom-right": "x=W-w-W*0.025:y=H-h-W*0.025",
    }
    assert expected_grid_coords == OVERLAY_COORDS_BY_POSITION
    extra_positions: tuple[WatermarkPosition, ...] = (
        "top-left",
        "top-center",
        "top-right",
        "middle-left",
        "center",
        "middle-right",
        "bottom-center",
        "bottom-right",
    )
    seen_etags: set[str] = {res_a.etag}
    for pos in extra_positions:
        pos_res = await service.prepare_download(clip.id, position=pos)
        expected_filter = build_watermark_filter_complex(pos)
        assert expected_grid_coords[pos] in expected_filter
        assert expected_filter in captured_commands[-1]
        assert f"full-{pos}-none" in pos_res.etag
        seen_etags.add(pos_res.etag)
    assert len(seen_etags) == 9

    # 5. Icon variant uses clipai-watermark-icon.png and generates a separate cache entry
    icon_res = await service.prepare_download(clip.id, variant="icon", position="top-right")
    assert captured_overlay_paths[-1] == str(WATERMARK_ICON_ASSET_PATH)
    assert "icon-top-right-none" in icon_res.etag

    # 6. include_username=True composes a stacked Pillow PNG and uses a distinct cache key/ETag
    user_res = await service.prepare_download(
        clip.id,
        variant="full",
        position="bottom-right",
        include_username=True,
    )
    assert captured_overlay_paths[-1].endswith("watermark-composed.png")
    assert build_watermark_filter_complex("bottom-right", stacked=True) in captured_commands[-1]
    assert "full-bottom-right-owner_br" in user_res.etag
    assert user_res.etag != res_a.etag

    # Fallback to current_user.username when clip.author is None, and 'none' when anonymous
    authorless_clip = _make_clip(owner, attach_author=False)
    service._clip_repo.get_by_id.return_value = authorless_clip
    viewer_fallback_res = await service.prepare_download(
        authorless_clip.id,
        current_user=viewer,
        include_username=True,
    )
    assert "full-bottom-left-viewer_br" in viewer_fallback_res.etag

    anon_fallback_res = await service.prepare_download(
        authorless_clip.id,
        current_user=None,
        include_username=True,
    )
    assert "full-bottom-left-none" in anon_fallback_res.etag

    # 7. Error paths: missing asset (503), missing binary (503), timeout/non-zero/empty (502)
    service._clip_repo.get_by_id.return_value = clip
    cached_store.clear()
    missing_asset_service = ClipWatermarkService(
        session=session,
        storage_service=storage,
        watermark_path=tmp_path / "does-not-exist.png",
        lock_registry=_ClipWatermarkLockRegistry(),
    )
    missing_asset_service._clip_repo = service._clip_repo
    with pytest.raises(AppError) as missing_asset_exc:
        await missing_asset_service.prepare_download(clip.id, current_user=None)
    assert missing_asset_exc.value.status_code == 503
    assert missing_asset_exc.value.code == "WATERMARK_PROCESSING_UNAVAILABLE"

    monkeypatch.setattr(
        subprocess,
        "run",
        MagicMock(side_effect=FileNotFoundError("ffmpeg not found")),
    )
    with pytest.raises(AppError) as no_bin_exc:
        await service.prepare_download(clip.id, current_user=None)
    assert no_bin_exc.value.status_code == 503
    assert no_bin_exc.value.code == "WATERMARK_PROCESSING_UNAVAILABLE"

    monkeypatch.setattr(
        subprocess,
        "run",
        MagicMock(side_effect=subprocess.TimeoutExpired(cmd=["ffmpeg"], timeout=120)),
    )
    with pytest.raises(AppError) as timeout_exc:
        await service.prepare_download(clip.id, current_user=None)
    assert timeout_exc.value.status_code == 502
    assert timeout_exc.value.code == "WATERMARK_PROCESSING_FAILED"

    def _failing_subprocess_run(
        cmd: list[str],
        **_kwargs: Any,
    ) -> subprocess.CompletedProcess[bytes]:
        return subprocess.CompletedProcess(
            args=cmd,
            returncode=1,
            stdout=b"",
            stderr=b"Invalid data found when processing",
        )

    monkeypatch.setattr(subprocess, "run", _failing_subprocess_run)
    with pytest.raises(AppError) as fail_code_exc:
        await service.prepare_download(clip.id, current_user=None)
    assert fail_code_exc.value.status_code == 502
    assert fail_code_exc.value.code == "WATERMARK_PROCESSING_FAILED"

    def _empty_output_subprocess_run(
        cmd: list[str],
        **_kwargs: Any,
    ) -> subprocess.CompletedProcess[bytes]:
        Path(cmd[-1]).write_bytes(b"")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(subprocess, "run", _empty_output_subprocess_run)
    with pytest.raises(AppError) as empty_out_exc:
        await service.prepare_download(clip.id, current_user=None)
    assert empty_out_exc.value.status_code == 502
    assert empty_out_exc.value.code == "WATERMARK_PROCESSING_FAILED"
