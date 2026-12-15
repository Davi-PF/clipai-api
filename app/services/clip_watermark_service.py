"""Watermarked clip download service powered by FFmpeg, Pillow, and Cloudflare R2 caching."""

import asyncio
import hashlib
import logging
import subprocess
import tempfile
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Literal
from uuid import UUID

from fastapi import status
from PIL import Image, ImageDraw, ImageFilter, ImageFont
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import AppError
from app.core.privacy import are_friends, ensure_clip_viewable
from app.models.clip import Clip
from app.models.user import User
from app.repositories.clip_repository import ClipRepository
from app.services.storage_service import WATERMARKED_VIDEO_CACHE_VERSION, StorageService

logger = logging.getLogger(__name__)

WatermarkPosition = Literal[
    "top-left",
    "top-center",
    "top-right",
    "middle-left",
    "center",
    "middle-right",
    "bottom-left",
    "bottom-center",
    "bottom-right",
]
WatermarkVariant = Literal["full", "icon"]

_ASSETS_DIR = Path(__file__).resolve().parent.parent / "assets"
WATERMARK_ASSET_PATH = _ASSETS_DIR / "clipai-watermark.png"
WATERMARK_ICON_ASSET_PATH = _ASSETS_DIR / "clipai-watermark-icon.png"
WATERMARK_FONT_PATH = _ASSETS_DIR / "BebasNeue-Regular.ttf"
WATERMARK_OPACITY_ALPHA = 102  # ~40% of 255

OVERLAY_COORDS_BY_POSITION: dict[WatermarkPosition, str] = {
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


WATERMARK_HEIGHT_RATIO = 0.045
WATERMARK_STACKED_HEIGHT_RATIO = 0.068
_CENTER_ALIGNED_POSITIONS: frozenset[WatermarkPosition] = frozenset(
    {"top-center", "center", "bottom-center"}
)
_RIGHT_ALIGNED_POSITIONS: frozenset[WatermarkPosition] = frozenset(
    {"top-right", "middle-right", "bottom-right"}
)


def build_watermark_filter_complex(
    position: WatermarkPosition = "bottom-left",
    *,
    stacked: bool = False,
) -> str:
    """Build FFmpeg scale2ref + overlay filter graph for the requested corner position."""
    coords = OVERLAY_COORDS_BY_POSITION[position]
    height_ratio = WATERMARK_STACKED_HEIGHT_RATIO if stacked else WATERMARK_HEIGHT_RATIO
    return f"[1:v][0:v]scale2ref=w=oh*mdar:h=ih*{height_ratio}[wm][base];[base][wm]overlay={coords}"


WATERMARK_FILTER_COMPLEX = build_watermark_filter_complex("bottom-left")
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
    etag: str
    stream: AsyncGenerator[bytes, None]


@dataclass(frozen=True, slots=True)
class _WatermarkRenderConfig:
    """Resolved per-request watermark parameters passed to FFmpeg and Pillow composition."""

    position: WatermarkPosition
    variant: WatermarkVariant
    base_asset_path: Path
    username_label: str | None


def _is_non_empty_file(path: Path) -> bool:
    """Return True when path points to an existing non-empty regular file."""
    return path.is_file() and path.stat().st_size > 0


@lru_cache(maxsize=16)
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


def _load_username_font(font_path: Path, size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    """Load bundled Bebas Neue TrueType font with safe Pillow fallback."""
    if font_path.is_file():
        return ImageFont.truetype(str(font_path), size=size)
    return ImageFont.load_default(size=size)


def _resolve_horizontal_x(position: WatermarkPosition, canvas_w: int, item_w: int) -> int:
    """Compute horizontal offset aligning an item left, center, or right by grid column."""
    if position in _RIGHT_ALIGNED_POSITIONS:
        return canvas_w - item_w
    if position in _CENTER_ALIGNED_POSITIONS:
        return (canvas_w - item_w) // 2
    return 0


def compose_watermark_with_username(
    base_asset_path: Path,
    username_label: str,
    output_png_path: Path,
    *,
    position: WatermarkPosition = "bottom-left",
    font_path: Path = WATERMARK_FONT_PATH,
) -> None:
    """Stack '@username' below the watermark PNG aligned to the chosen corner edge."""
    with Image.open(base_asset_path) as raw_base:
        base_img = raw_base.convert("RGBA")

    scale = 2  # 2x supersampling for crisp text edges via LANCZOS downsampling
    hi_base_h = base_img.height * scale
    # ~55-60% of the main CLIPAÍ wordmark height (~112px in 1x -> ~64px in 1x)
    font_size = max(24, round(hi_base_h * 0.37))
    font = _load_username_font(font_path, size=font_size)

    measure_draw = ImageDraw.Draw(Image.new("RGBA", (1, 1), (0, 0, 0, 0)))
    bbox = measure_draw.textbbox((0, 0), username_label, font=font)
    text_w = max(1, int(bbox[2] - bbox[0]))
    text_h = max(1, int(bbox[3] - bbox[1]))

    shadow_offset = max(4, round(font_size * 0.05))
    blur_radius = max(4, round(font_size * 0.08))
    pad = blur_radius * 2 + shadow_offset
    pad_top = blur_radius

    hi_row_w = text_w + pad * 2
    hi_row_h = text_h + pad_top + pad
    text_x = pad - int(bbox[0])
    text_y = pad_top - int(bbox[1])

    shadow_layer = Image.new("RGBA", (hi_row_w, hi_row_h), (0, 0, 0, 0))
    ImageDraw.Draw(shadow_layer).text(
        (text_x + shadow_offset, text_y + shadow_offset),
        username_label,
        font=font,
        fill=(0, 0, 0, 215),
    )
    blurred_shadow = shadow_layer.filter(ImageFilter.GaussianBlur(radius=blur_radius))

    fg_layer = Image.new("RGBA", (hi_row_w, hi_row_h), (0, 0, 0, 0))
    ImageDraw.Draw(fg_layer).text(
        (text_x, text_y),
        username_label,
        font=font,
        fill=(255, 255, 255, 255),
    )

    hi_row = Image.alpha_composite(blurred_shadow, fg_layer)
    text_row = hi_row.resize(
        (max(1, hi_row_w // scale), max(1, hi_row_h // scale)),
        Image.Resampling.LANCZOS,
    )
    r_ch, g_ch, b_ch, a_ch = text_row.split()
    opacity_scale = WATERMARK_OPACITY_ALPHA / 255.0
    subtle_row = Image.merge(
        "RGBA",
        (r_ch, g_ch, b_ch, a_ch.point(lambda p: round(p * opacity_scale))),
    )

    vertical_gap = 6
    canvas_w = max(base_img.width, subtle_row.width)
    canvas_h = base_img.height + vertical_gap + subtle_row.height

    base_x = _resolve_horizontal_x(position, canvas_w, base_img.width)
    text_row_x = _resolve_horizontal_x(position, canvas_w, subtle_row.width)

    combined = Image.new("RGBA", (canvas_w, canvas_h), (0, 0, 0, 0))
    combined.alpha_composite(base_img, (base_x, 0))
    combined.alpha_composite(subtle_row, (text_row_x, base_img.height + vertical_gap))
    combined.save(output_png_path, format="PNG", optimize=True)


class _ClipWatermarkLockRegistry:
    """Per-cache-key asyncio.Lock registry ensuring at most one concurrent FFmpeg run."""

    def __init__(self) -> None:
        self._locks: dict[str, asyncio.Lock] = {}

    def get(self, lock_key: str) -> asyncio.Lock:
        """Return or initialize the lock bound to lock_key."""
        lock = self._locks.get(lock_key)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[lock_key] = lock
        return lock

    def release_if_idle(self, lock_key: str, lock: asyncio.Lock) -> None:
        """Remove lock entry once no coroutine holds it to prevent unbounded growth."""
        if not lock.locked() and self._locks.get(lock_key) is lock:
            self._locks.pop(lock_key, None)


_clip_watermark_locks = _ClipWatermarkLockRegistry()


class ClipWatermarkService:
    """Burns the official ClipAI PNG watermark via FFmpeg and caches the MP4 in R2."""

    def __init__(
        self,
        session: AsyncSession,
        storage_service: StorageService,
        *,
        watermark_path: Path | None = None,
        icon_watermark_path: Path | None = None,
        font_path: Path | None = None,
        ffmpeg_binary: str = "ffmpeg",
        lock_registry: _ClipWatermarkLockRegistry | None = None,
    ) -> None:
        self._session = session
        self._storage = storage_service
        self._clip_repo = ClipRepository(session)
        self._watermark_path = watermark_path or WATERMARK_ASSET_PATH
        self._icon_watermark_path = icon_watermark_path or WATERMARK_ICON_ASSET_PATH
        self._font_path = font_path or WATERMARK_FONT_PATH
        self._ffmpeg_binary = ffmpeg_binary
        self._locks = lock_registry or _clip_watermark_locks

    async def prepare_download(
        self,
        clip_id: UUID,
        *,
        current_user: User | None = None,
        position: WatermarkPosition = "bottom-left",
        variant: WatermarkVariant = "full",
        include_username: bool = False,
    ) -> WatermarkedDownloadResult:
        """Validate clip visibility, ensure watermarked cache exists, and open R2 stream."""
        clip = await self._get_readable_ready_clip(
            clip_id,
            current_user,
            load_author=include_username,
        )
        base_asset_path = self._resolve_asset_path(variant)
        username_label, username_segment = self._resolve_username(
            clip,
            current_user=current_user,
            include_username=include_username,
        )
        cache_version = await asyncio.to_thread(
            compute_watermark_cache_version,
            base_asset_path,
        )
        cache_key = StorageService.build_watermarked_video_key(
            clip.id,
            version=cache_version,
            position=position,
            variant=variant,
            username=username_segment if include_username else None,
        )
        render_config = _WatermarkRenderConfig(
            position=position,
            variant=variant,
            base_asset_path=base_asset_path,
            username_label=username_label,
        )

        await self._ensure_watermarked_cached(clip, cache_key, render_config)
        content_length, stream = await self._storage.open_download_stream(cache_key)
        etag = f'"{cache_version}-{variant}-{position}-{username_segment}"'

        return WatermarkedDownloadResult(
            clip_id=clip.id,
            filename=f"clipai-{clip.id}.mp4",
            content_type=WATERMARK_CONTENT_TYPE,
            content_length=content_length,
            etag=etag,
            stream=stream,
        )

    def _resolve_asset_path(self, variant: WatermarkVariant) -> Path:
        """Return the base PNG asset matching the requested watermark variant."""
        if variant == "icon":
            return self._icon_watermark_path
        return self._watermark_path

    @staticmethod
    def _resolve_username(
        clip: Clip,
        *,
        current_user: User | None,
        include_username: bool,
    ) -> tuple[str | None, str]:
        """Resolve display '@username' label and normalized cache key segment."""
        if not include_username:
            return None, "none"

        raw_username: str | None = None
        if clip.author is not None and clip.author.username:
            raw_username = clip.author.username
        elif current_user is not None and current_user.username:
            raw_username = current_user.username

        cleaned = raw_username.strip().lstrip("@") if raw_username else ""
        if not cleaned:
            return None, "none"

        segment = StorageService.sanitize_cache_segment(cleaned)
        return f"@{cleaned}", segment

    async def _ensure_watermarked_cached(
        self,
        clip: Clip,
        cache_key: str,
        render_config: _WatermarkRenderConfig,
    ) -> None:
        """Reuse cached watermarked MP4 or generate it once under a per-key async lock."""
        if await self._storage.object_exists(cache_key):
            return

        lock = self._locks.get(cache_key)
        try:
            async with lock:
                if await self._storage.object_exists(cache_key):
                    return
                await self._generate_and_cache(clip, cache_key, render_config)
        finally:
            self._locks.release_if_idle(cache_key, lock)

    async def _generate_and_cache(
        self,
        clip: Clip,
        cache_key: str,
        render_config: _WatermarkRenderConfig,
    ) -> None:
        """Download source video, compose optional username PNG, run FFmpeg, and cache MP4."""
        source_ext = "webm" if clip.mime_type == "video/webm" else "mp4"
        with tempfile.TemporaryDirectory(prefix="clipai-wm-") as tmp_dir:
            tmp_path = Path(tmp_dir)
            input_path = tmp_path / f"source.{source_ext}"
            output_path = tmp_path / f"clipai-{clip.id}.mp4"

            overlay_png = await self._prepare_overlay_png(
                clip.id,
                render_config,
                tmp_path,
            )
            await self._storage.download_file(clip.video_object_key, str(input_path))
            await self._run_ffmpeg(
                clip.id,
                input_path,
                overlay_png,
                output_path,
                position=render_config.position,
                stacked=render_config.username_label is not None,
            )
            await self._storage.upload_file(
                str(output_path),
                cache_key,
                content_type=WATERMARK_CONTENT_TYPE,
            )

    async def _prepare_overlay_png(
        self,
        clip_id: UUID,
        render_config: _WatermarkRenderConfig,
        tmp_path: Path,
    ) -> Path:
        """Verify base watermark PNG exists and optionally compose '@username' via Pillow."""
        watermark_exists = await asyncio.to_thread(render_config.base_asset_path.is_file)
        if not watermark_exists:
            logger.error(
                "Watermark asset missing at %s while processing clip_id=%s",
                render_config.base_asset_path,
                clip_id,
            )
            raise AppError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code=WATERMARK_PROCESSING_UNAVAILABLE_CODE,
                message=_WATERMARK_UNAVAILABLE_MSG,
            )

        if render_config.username_label is None:
            return render_config.base_asset_path

        composed_png = tmp_path / "watermark-composed.png"
        await asyncio.to_thread(
            compose_watermark_with_username,
            render_config.base_asset_path,
            render_config.username_label,
            composed_png,
            position=render_config.position,
            font_path=self._font_path,
        )
        return composed_png

    def _build_ffmpeg_command(
        self,
        input_path: Path,
        watermark_path: Path,
        output_path: Path,
        *,
        position: WatermarkPosition = "bottom-left",
        stacked: bool = False,
    ) -> list[str]:
        """Build safe FFmpeg argument vector (no shell interpolation)."""
        return [
            self._ffmpeg_binary,
            "-y",
            "-i",
            str(input_path),
            "-i",
            str(watermark_path),
            "-filter_complex",
            build_watermark_filter_complex(position, stacked=stacked),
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

    async def _run_ffmpeg(
        self,
        clip_id: UUID,
        input_path: Path,
        watermark_path: Path,
        output_path: Path,
        *,
        position: WatermarkPosition = "bottom-left",
        stacked: bool = False,
    ) -> None:
        """Execute FFmpeg in a worker thread and map binary/encoding failures to 502/503."""
        command = self._build_ffmpeg_command(
            input_path,
            watermark_path,
            output_path,
            position=position,
            stacked=stacked,
        )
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
        *,
        load_author: bool = False,
    ) -> Clip:
        """Fetch ready clip by UUID and enforce clip privacy rules."""
        clip = await self._clip_repo.get_by_id(clip_id, load_relations=load_author)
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
