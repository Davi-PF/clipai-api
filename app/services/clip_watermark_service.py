"""Watermarked clip download service powered by FFmpeg and Cloudflare R2 caching."""

import asyncio
import hashlib
import logging
import subprocess
import tempfile
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from uuid import UUID

from fastapi import status
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.core.privacy import are_friends, ensure_clip_viewable
from app.models.clip import Clip
from app.models.user import User
from app.repositories.clip_repository import ClipRepository
from app.services.storage_service import WATERMARKED_VIDEO_CACHE_VERSION, StorageService

logger = logging.getLogger(__name__)

WATERMARK_ASSET_PATH = Path(__file__).resolve().parent.parent / "assets" / "clipai-watermark.png"
WATERMARK_FILTER_COMPLEX = (
    "[1:v][0:v]scale2ref=w=oh*mdar:h=ih*0.045[wm][base];[base][wm]overlay=x=W*0.03:y=H-h-H*0.05"
)
WATERMARK_CONTENT_TYPE = "video/mp4"
FFMPEG_TIMEOUT_SECONDS = 120
WATERMARK_PROCESSING_FAILED_CODE = "WATERMARK_PROCESSING_FAILED"
WATERMARK_PROCESSING_UNAVAILABLE_CODE = "WATERMARK_PROCESSING_UNAVAILABLE"
_WATERMARK_FAILED_MSG = (
    "Não foi possível gerar o vídeo com marca d'água no momento. Tente novamente mais tarde."
)
_WATERMARK_UNAVAILABLE_MSG = (
    "O serviço de processamento de vídeo está temporariamente indisponível. "
    "Tente novamente mais tarde."
)


@dataclass(frozen=True, slots=True)
class WatermarkedDownloadResult:
    """Streaming payload metadata for GET /api/v1/clips/{clip_id}/download."""

    clip_id: UUID
    filename: str
    content_type: str
    content_length: int | None
    stream: AsyncGenerator[bytes, None]


def _is_non_empty_file(path: Path) -> bool:
    """Return True when path points to an existing non-empty regular file."""
    return path.is_file() and path.stat().st_size > 0


@lru_cache(maxsize=8)
def _hash_watermark_asset(path_str: str, mtime_ns: int, size_bytes: int) -> str:
    """Compute short SHA-256 fingerprint for a watermark asset file."""
    _ = (mtime_ns, size_bytes)
    digest = hashlib.sha256(Path(path_str).read_bytes()).hexdigest()[:8]
    return f"{WATERMARKED_VIDEO_CACHE_VERSION}-{digest}"


def compute_watermark_cache_version(watermark_path: Path = WATERMARK_ASSET_PATH) -> str:
    """Derive a deterministic cache version segment from the watermark PNG content."""
    if not watermark_path.is_file():
        return WATERMARKED_VIDEO_CACHE_VERSION
    stat = watermark_path.stat()
    return _hash_watermark_asset(str(watermark_path.resolve()), stat.st_mtime_ns, stat.st_size)


class _ClipWatermarkLockRegistry:
    """Per-clip asyncio.Lock registry ensuring at most one concurrent FFmpeg run per clip."""

    def __init__(self) -> None:
        self._locks: dict[UUID, asyncio.Lock] = {}

    def get(self, clip_id: UUID) -> asyncio.Lock:
        """Return or initialize the lock bound to clip_id."""
        lock = self._locks.get(clip_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[clip_id] = lock
        return lock

    def release_if_idle(self, clip_id: UUID, lock: asyncio.Lock) -> None:
        """Remove lock entry once no coroutine holds it to prevent unbounded growth."""
        if not lock.locked() and self._locks.get(clip_id) is lock:
            self._locks.pop(clip_id, None)


_clip_watermark_locks = _ClipWatermarkLockRegistry()


class ClipWatermarkService:
    """Burns the official ClipAI PNG watermark via FFmpeg and caches the MP4 in R2."""

    def __init__(
        self,
        session: AsyncSession,
        storage_service: StorageService,
        *,
        watermark_path: Path | None = None,
        ffmpeg_binary: str = "ffmpeg",
        lock_registry: _ClipWatermarkLockRegistry | None = None,
    ) -> None:
        self._session = session
        self._storage = storage_service
        self._clip_repo = ClipRepository(session)
        self._watermark_path = watermark_path or WATERMARK_ASSET_PATH
        self._ffmpeg_binary = ffmpeg_binary
        self._locks = lock_registry or _clip_watermark_locks

    async def prepare_download(
        self,
        clip_id: UUID,
        *,
        current_user: User | None = None,
    ) -> WatermarkedDownloadResult:
        """Validate clip visibility, ensure watermarked cache exists, and open R2 stream."""
        clip = await self._get_readable_ready_clip(clip_id, current_user)
        cache_version = await asyncio.to_thread(
            compute_watermark_cache_version,
            self._watermark_path,
        )
        cache_key = StorageService.build_watermarked_video_key(clip.id, version=cache_version)

        await self._ensure_watermarked_cached(clip, cache_key)
        content_length, stream = await self._storage.open_download_stream(cache_key)

        return WatermarkedDownloadResult(
            clip_id=clip.id,
            filename=f"clipai-{clip.id}.mp4",
            content_type=WATERMARK_CONTENT_TYPE,
            content_length=content_length,
            stream=stream,
        )

    async def _ensure_watermarked_cached(self, clip: Clip, cache_key: str) -> None:
        """Reuse cached watermarked MP4 or generate it once under a per-clip async lock."""
        if await self._storage.object_exists(cache_key):
            return

        lock = self._locks.get(clip.id)
        try:
            async with lock:
                if await self._storage.object_exists(cache_key):
                    return
                await self._generate_and_cache(clip, cache_key)
        finally:
            self._locks.release_if_idle(clip.id, lock)

    async def _generate_and_cache(self, clip: Clip, cache_key: str) -> None:
        """Download source video, burn watermark via FFmpeg, upload MP4, and clean temp files."""
        source_ext = "webm" if clip.mime_type == "video/webm" else "mp4"
        with tempfile.TemporaryDirectory(prefix="clipai-wm-") as tmp_dir:
            tmp_path = Path(tmp_dir)
            input_path = tmp_path / f"source.{source_ext}"
            output_path = tmp_path / f"clipai-{clip.id}.mp4"

            await self._storage.download_file(clip.video_object_key, str(input_path))
            await self._run_ffmpeg(clip.id, input_path, output_path)
            await self._storage.upload_file(
                str(output_path),
                cache_key,
                content_type=WATERMARK_CONTENT_TYPE,
            )

    def _build_ffmpeg_command(self, input_path: Path, output_path: Path) -> list[str]:
        """Build safe FFmpeg argument vector (no shell interpolation)."""
        return [
            self._ffmpeg_binary,
            "-y",
            "-i",
            str(input_path),
            "-i",
            str(self._watermark_path),
            "-filter_complex",
            WATERMARK_FILTER_COMPLEX,
            "-c:v",
            "libx264",
            "-preset",
            "veryfast",
            "-crf",
            "22",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "copy",
            "-movflags",
            "+faststart",
            str(output_path),
        ]

    async def _run_ffmpeg(self, clip_id: UUID, input_path: Path, output_path: Path) -> None:
        """Execute FFmpeg asynchronously and map binary/encoding failures to 502/503."""
        watermark_exists = await asyncio.to_thread(self._watermark_path.is_file)
        if not watermark_exists:
            logger.error(
                "Watermark asset missing at %s while processing clip_id=%s",
                self._watermark_path,
                clip_id,
            )
            raise AppError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code=WATERMARK_PROCESSING_UNAVAILABLE_CODE,
                message=_WATERMARK_UNAVAILABLE_MSG,
            )

        command = self._build_ffmpeg_command(input_path, output_path)
        try:
            completed = await asyncio.to_thread(
                subprocess.run,
                command,
                capture_output=True,
                text=False,
                check=False,
                timeout=FFMPEG_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired as exc:
            logger.error(
                "FFmpeg timed out after %ss for clip_id=%s",
                FFMPEG_TIMEOUT_SECONDS,
                clip_id,
            )
            raise AppError(
                status_code=status.HTTP_502_BAD_GATEWAY,
                code=WATERMARK_PROCESSING_FAILED_CODE,
                message=_WATERMARK_FAILED_MSG,
            ) from exc
        except OSError as exc:
            logger.error(
                "Failed to spawn FFmpeg binary=%s for clip_id=%s: %s",
                self._ffmpeg_binary,
                clip_id,
                exc,
            )
            raise AppError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code=WATERMARK_PROCESSING_UNAVAILABLE_CODE,
                message=_WATERMARK_UNAVAILABLE_MSG,
            ) from exc

        output_ready = await asyncio.to_thread(_is_non_empty_file, output_path)
        if completed.returncode != 0 or not output_ready:
            stderr_bytes = completed.stderr or b""
            stderr_excerpt = stderr_bytes.decode("utf-8", errors="replace").strip()[-500:]
            logger.error(
                "FFmpeg failed for clip_id=%s (exit_code=%s, output_ready=%s): %s",
                clip_id,
                completed.returncode,
                output_ready,
                stderr_excerpt,
            )
            raise AppError(
                status_code=status.HTTP_502_BAD_GATEWAY,
                code=WATERMARK_PROCESSING_FAILED_CODE,
                message=_WATERMARK_FAILED_MSG,
            )

    async def _get_readable_ready_clip(
        self,
        clip_id: UUID,
        current_user: User | None,
    ) -> Clip:
        """Fetch ready clip by UUID and enforce clip privacy rules."""
        clip = await self._clip_repo.get_by_id(clip_id, load_relations=False)
        if clip is None or clip.status != "ready":
            raise AppError(
                status_code=status.HTTP_404_NOT_FOUND,
                code="RESOURCE_NOT_FOUND",
                message="O clipe solicitado não foi encontrado.",
            )

        is_owner = current_user is not None and clip.user_id == current_user.id
        is_friend = (
            await are_friends(self._session, current_user.id, clip.user_id)
            if clip.privacy == "friends" and current_user is not None and not is_owner
            else False
        )
        ensure_clip_viewable(clip, current_user, is_friend=is_friend)
        return clip
