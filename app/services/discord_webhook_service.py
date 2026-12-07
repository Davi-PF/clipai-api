"""Asynchronous Discord Webhook notification and validation test service."""

import logging

import httpx
from fastapi import status

from app.core.config import Settings, get_settings
from app.core.exceptions import AppError
from app.core.validators import mask_discord_webhook_url, validate_discord_webhook_url

logger = logging.getLogger(__name__)

DISCORD_WEBHOOK_USERNAME = "CLIPAÍ"
DISCORD_WEBHOOK_TEST_MESSAGE = (
    "✅ Webhook conectado com sucesso ao **CLIPAÍ**! "
    "Novos clipes públicos aparecerão automaticamente aqui."
)
DISCORD_WEBHOOK_TIMEOUT_SECONDS = 5.0


class DiscordWebhookService:
    """Dispatches non-blocking notifications and test pings to Discord webhooks."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        timeout_seconds: float = DISCORD_WEBHOOK_TIMEOUT_SECONDS,
    ) -> None:
        self._settings = settings or get_settings()
        self._timeout_seconds = timeout_seconds

    def build_clip_url(self, slug: str) -> str:
        """Build canonical public watch URL for Discord OpenGraph unfurling."""
        return f"{self._settings.frontend_url.rstrip('/')}/c/{slug}"

    def format_clip_message(
        self,
        *,
        author_name: str,
        slug: str,
        game_name: str | None = None,
        collection_title: str | None = None,
    ) -> str:
        """Format plain-text Discord message so Discord unfurls /c/[slug] og:video natively."""
        clean_author = author_name.strip() or "Alguém"
        clean_game = game_name.strip() if game_name else ""
        clean_collection = collection_title.strip() if collection_title else ""
        clip_url = self.build_clip_url(slug)

        if clean_collection:
            game_part = f" de **{clean_game}**" if clean_game else ""
            return (
                f"🎬 **{clean_author}** adicionou um clipe{game_part} "
                f"na coleção **{clean_collection}**: {clip_url}"
            )

        game_part = f" de **{clean_game}**" if clean_game else ""
        return f"🎬 **{clean_author}** publicou um novo clipe{game_part}: {clip_url}"

    async def send_test_message(self, webhook_url: str) -> None:
        """Validate a Discord webhook URL and send a test confirmation message."""
        validated_url = self._require_valid_webhook_url(webhook_url)
        payload = {
            "username": DISCORD_WEBHOOK_USERNAME,
            "content": DISCORD_WEBHOOK_TEST_MESSAGE,
        }
        masked_url = mask_discord_webhook_url(validated_url)

        try:
            async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
                response = await client.post(validated_url, json=payload)
        except httpx.TimeoutException as exc:
            logger.warning("Discord webhook test timed out for %s", masked_url)
            raise AppError(
                status_code=status.HTTP_502_BAD_GATEWAY,
                code="DISCORD_WEBHOOK_FAILED",
                message=(
                    "Tempo limite excedido ao tentar conectar ao webhook do Discord. "
                    "Tente novamente."
                ),
            ) from exc
        except httpx.HTTPError as exc:
            logger.warning("Discord webhook test network failure for %s: %s", masked_url, exc)
            raise AppError(
                status_code=status.HTTP_502_BAD_GATEWAY,
                code="DISCORD_WEBHOOK_FAILED",
                message="Não foi possível conectar ao servidor do Discord para testar o webhook.",
            ) from exc

        if response.status_code >= 400:
            logger.warning(
                "Discord webhook test rejected for %s with status=%s",
                masked_url,
                response.status_code,
            )
            self._raise_for_discord_status(response.status_code)

    async def dispatch_clip_notification(
        self,
        *,
        webhook_url: str,
        author_name: str,
        slug: str,
        game_name: str | None = None,
        collection_title: str | None = None,
    ) -> None:
        """Send a non-blocking clip notification to Discord; swallow errors for BackgroundTasks."""
        try:
            validated_url = validate_discord_webhook_url(webhook_url)
        except ValueError:
            logger.warning("Skipped Discord webhook dispatch due to invalid stored URL.")
            return

        if validated_url is None:
            return

        masked_url = mask_discord_webhook_url(validated_url)
        payload = {
            "username": DISCORD_WEBHOOK_USERNAME,
            "content": self.format_clip_message(
                author_name=author_name,
                slug=slug,
                game_name=game_name,
                collection_title=collection_title,
            ),
        }

        try:
            async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
                response = await client.post(validated_url, json=payload)
        except httpx.HTTPError as exc:
            logger.warning(
                "Discord webhook dispatch failed for %s: %s",
                masked_url,
                exc,
            )
            return

        if response.status_code >= 400:
            logger.warning(
                "Discord webhook dispatch returned status=%s for %s",
                response.status_code,
                masked_url,
            )

    @staticmethod
    def _require_valid_webhook_url(webhook_url: str) -> str:
        try:
            validated = validate_discord_webhook_url(webhook_url)
        except ValueError as exc:
            raise AppError(
                status_code=status.HTTP_400_BAD_REQUEST,
                code="BAD_REQUEST",
                message=str(exc),
            ) from exc
        if validated is None:
            raise AppError(
                status_code=status.HTTP_400_BAD_REQUEST,
                code="BAD_REQUEST",
                message="Informe uma URL de webhook do Discord válida.",
            )
        return validated

    @staticmethod
    def _raise_for_discord_status(status_code: int) -> None:
        if status_code == status.HTTP_429_TOO_MANY_REQUESTS:
            raise AppError(
                status_code=status.HTTP_502_BAD_GATEWAY,
                code="DISCORD_WEBHOOK_FAILED",
                message=(
                    "O Discord limitou temporariamente os envios para este webhook. "
                    "Tente novamente em instantes."
                ),
            )
        if status_code < status.HTTP_500_INTERNAL_SERVER_ERROR:
            raise AppError(
                status_code=status.HTTP_400_BAD_REQUEST,
                code="DISCORD_WEBHOOK_FAILED",
                message=(
                    "O Discord recusou o webhook informado. "
                    "Verifique se a URL está ativa e correta."
                ),
            )
        raise AppError(
            status_code=status.HTTP_502_BAD_GATEWAY,
            code="DISCORD_WEBHOOK_FAILED",
            message=(
                "O Discord retornou um erro temporário ao receber o teste do webhook. "
                "Tente novamente."
            ),
        )
