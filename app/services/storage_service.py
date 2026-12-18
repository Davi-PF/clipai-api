"""Cloudflare R2 S3-compatible object storage service."""

import asyncio
import logging
import re
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import status

from app.core.config import Settings
from app.core.exceptions import AppError

logger = logging.getLogger(__name__)

_VIDEO_EXTENSION_BY_MIME: dict[str, str] = {
    "video/mp4": "mp4",
    "video/webm": "webm",
}

_THUMBNAIL_EXTENSION_BY_MIME: dict[str, str] = {
    "image/jpeg": "jpg",
    "image/png": "png",
    "image/webp": "webp",
}
_NOT_FOUND_ERROR_CODES: frozenset[str] = frozenset({"404", "NoSuchKey", "NotFound"})
_STORAGE_UNAVAILABLE_CODE = "STORAGE_UNAVAILABLE"
WATERMARKED_VIDEO_CACHE_VERSION = "v4"
_SAFE_CACHE_SEGMENT_RE = re.compile(r"[^a-z0-9_.-]+")


@dataclass(frozen=True)
class StoredObjectMetadata:
    """Metadata returned by Cloudflare R2 HeadObject verification."""

    content_length: int
    content_type: str | None


class StorageService:
    """Async wrapper around boto3 S3 client configured for Cloudflare R2."""

    def __init__(self, settings: Settings, s3_client: Any = None) -> None:
        self._bucket_name = settings.r2_bucket_name
        self._public_base_url = settings.r2_public_base_url.rstrip("/")
        self._client = s3_client or boto3.client(
            "s3",
            endpoint_url=settings.effective_r2_endpoint_url,
            aws_access_key_id=settings.r2_access_key_id.get_secret_value(),
            aws_secret_access_key=settings.r2_secret_access_key.get_secret_value(),
            region_name=settings.r2_region,
            config=Config(signature_version="s3v4"),
        )

    @staticmethod
    def build_video_key(user_id: UUID, clip_id: UUID, mime_type: str) -> str:
        """Build deterministic R2 object key for a clip video."""
        extension = _VIDEO_EXTENSION_BY_MIME.get(mime_type)
        if extension is None:
            raise AppError(
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                code="UNSUPPORTED_MEDIA_TYPE",
                message="Formato de arquivo não suportado. Use apenas MP4 ou WebM.",
            )
        return f"clips/{user_id}/{clip_id}/video.{extension}"

    @staticmethod
    def build_thumbnail_key(user_id: UUID, clip_id: UUID, mime_type: str) -> str:
        """Build deterministic R2 object key for a clip thumbnail."""
        extension = _THUMBNAIL_EXTENSION_BY_MIME.get(mime_type)
        if extension is None:
            raise AppError(
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                code="UNSUPPORTED_MEDIA_TYPE",
                message="Formato de thumbnail não suportado. Use JPEG, PNG ou WebP.",
            )
        return f"clips/{user_id}/{clip_id}/thumb.{extension}"

    @staticmethod
    def build_avatar_key(user_id: UUID, avatar_uuid: UUID, mime_type: str) -> str:
        """Build deterministic R2 object key for a custom user avatar."""
        extension = _THUMBNAIL_EXTENSION_BY_MIME.get(mime_type)
        if extension is None:
            raise AppError(
                status_code=status.HTTP_415_UNSUPPORTED_MEDIA_TYPE,
                code="UNSUPPORTED_MEDIA_TYPE",
                message="Formato de imagem de avatar não suportado. Use JPEG, PNG ou WebP.",
            )
        return f"avatars/{user_id}/avatar-{avatar_uuid}.{extension}"

    @staticmethod
    def sanitize_cache_segment(value: str | None) -> str:
        """Normalize an optional cache key segment (e.g. username) to safe lowercase chars."""
        if not value:
            return "none"
        cleaned = _SAFE_CACHE_SEGMENT_RE.sub("_", value.strip().lstrip("@").lower()).strip("_")
        return cleaned or "none"

    @staticmethod
    def build_watermarked_video_key(
        clip_id: UUID,
        *,
        version: str = WATERMARKED_VIDEO_CACHE_VERSION,
        position: str = "bottom-left",
        variant: str = "full",
        username: str | None = None,
    ) -> str:
        """Build deterministic versioned R2 cache key for a watermarked clip download."""
        clean_version = version.strip().strip("/") or WATERMARKED_VIDEO_CACHE_VERSION
        clean_variant = variant.strip().strip("/") or "full"
        clean_position = position.strip().strip("/") or "bottom-left"
        clean_username = StorageService.sanitize_cache_segment(username)
        return (
            f"watermarked/{clean_version}/{clean_variant}/{clean_position}/"
            f"{clean_username}/{clip_id}.mp4"
        )

    async def generate_presigned_upload_url(
        self,
        object_key: str,
        content_type: str,
        expires_in: int = 600,
    ) -> str:
        """Generate a Presigned PUT URL for direct browser-to-R2 upload."""
        params = {
            "Bucket": self._bucket_name,
            "Key": object_key,
            "ContentType": content_type,
        }
        return await asyncio.to_thread(
            self._client.generate_presigned_url,
            "put_object",
            Params=params,
            ExpiresIn=expires_in,
        )

    async def verify_object_exists(self, object_key: str) -> StoredObjectMetadata:
        """Verify an uploaded object exists in R2 and return its size and Content-Type."""
        try:
            response = await asyncio.to_thread(
                self._client.head_object,
                Bucket=self._bucket_name,
                Key=object_key,
            )
        except (ClientError, BotoCoreError) as exc:
            logger.warning("R2 HeadObject failed for key=%s: %s", object_key, exc)
            raise AppError(
                status_code=status.HTTP_400_BAD_REQUEST,
                code="UPLOAD_VERIFICATION_FAILED",
                message="Não foi possível confirmar o envio do arquivo no servidor de mídia.",
            ) from exc

        return StoredObjectMetadata(
            content_length=int(response.get("ContentLength", 0)),
            content_type=response.get("ContentType"),
        )

    async def delete_objects(self, keys: list[str]) -> None:
        """Delete one or more R2 objects, ignoring missing keys safely."""
        valid_keys = [key for key in keys if key]
        if not valid_keys:
            return

        delete_payload = {
            "Objects": [{"Key": key} for key in valid_keys],
            "Quiet": True,
        }
        try:
            await asyncio.to_thread(
                self._client.delete_objects,
                Bucket=self._bucket_name,
                Delete=delete_payload,
            )
        except (ClientError, BotoCoreError) as exc:
            logger.warning("Failed to delete objects from R2 (%s): %s", valid_keys, exc)

    def build_public_url(self, object_key: str) -> str:
        """Combine configured public R2 base URL with an object key."""
        clean_key = object_key.lstrip("/")
        return f"{self._public_base_url}/{clean_key}"

    async def object_exists(self, object_key: str) -> bool:
        """Check whether an object exists in R2 without raising on 404."""
        try:
            await asyncio.to_thread(
                self._client.head_object,
                Bucket=self._bucket_name,
                Key=object_key,
            )
        except ClientError as exc:
            error_code = str(exc.response.get("Error", {}).get("Code", ""))
            http_status = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if http_status == status.HTTP_404_NOT_FOUND or error_code in _NOT_FOUND_ERROR_CODES:
                return False
            logger.warning("R2 HeadObject error for key=%s: %s", object_key, exc)
            raise AppError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code=_STORAGE_UNAVAILABLE_CODE,
                message="Não foi possível consultar o servidor de mídia no momento.",
            ) from exc
        except BotoCoreError as exc:
            logger.warning("R2 HeadObject transport error for key=%s: %s", object_key, exc)
            raise AppError(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                code=_STORAGE_UNAVAILABLE_CODE,
                message="Não foi possível consultar o servidor de mídia no momento.",
            ) from exc
        return True

    async def download_file(self, object_key: str, destination_path: str) -> None:
        """Download an object from R2 into a local file path."""
        try:
            await asyncio.to_thread(
                self._client.download_file,
                self._bucket_name,
                object_key,
                destination_path,
            )
        except (ClientError, BotoCoreError) as exc:
            logger.warning("R2 download_file failed for key=%s: %s", object_key, exc)
            raise AppError(
                status_code=status.HTTP_502_BAD_GATEWAY,
                code=_STORAGE_UNAVAILABLE_CODE,
                message="Não foi possível baixar o vídeo original do servidor de mídia.",
            ) from exc

    async def upload_file(
        self,
        source_path: str,
        object_key: str,
        *,
        content_type: str = "video/mp4",
    ) -> None:
        """Upload a local file to R2 with an explicit Content-Type."""
        try:
            await asyncio.to_thread(
                self._client.upload_file,
                source_path,
                self._bucket_name,
                object_key,
                ExtraArgs={"ContentType": content_type},
            )
        except (ClientError, BotoCoreError) as exc:
            logger.warning("R2 upload_file failed for key=%s: %s", object_key, exc)
            raise AppError(
                status_code=status.HTTP_502_BAD_GATEWAY,
                code=_STORAGE_UNAVAILABLE_CODE,
                message="Não foi possível salvar o vídeo processado no servidor de mídia.",
            ) from exc

    async def open_download_stream(
        self,
        object_key: str,
        *,
        chunk_size: int = 262_144,
    ) -> tuple[int | None, AsyncGenerator[bytes, None]]:
        """Open a non-blocking async byte stream for an R2 object."""
        try:
            response = await asyncio.to_thread(
                self._client.get_object,
                Bucket=self._bucket_name,
                Key=object_key,
            )
        except (ClientError, BotoCoreError) as exc:
            logger.warning("R2 get_object failed for key=%s: %s", object_key, exc)
            raise AppError(
                status_code=status.HTTP_502_BAD_GATEWAY,
                code=_STORAGE_UNAVAILABLE_CODE,
                message="Não foi possível transmitir o vídeo a partir do servidor de mídia.",
            ) from exc

        raw_length = response.get("ContentLength")
        content_length = int(raw_length) if raw_length is not None else None
        body = response["Body"]

        async def _iterate_body() -> AsyncGenerator[bytes, None]:
            try:
                while True:
                    chunk = await asyncio.to_thread(body.read, chunk_size)
                    if not chunk:
                        break
                    yield chunk
            finally:
                await asyncio.to_thread(body.close)

        return content_length, _iterate_body()
