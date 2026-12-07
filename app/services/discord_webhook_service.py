"""Asynchronous global Discord Webhook notification service."""

import logging

import httpx

from app.core.config import Settings, get_settings

logger = logging.getLogger(__name__)

DISCORD_WEBHOOK_USERNAME = "CLIPAÍ"
DISCORD_WEBHOOK_TIMEOUT_SECONDS = 5.0


def _mask_webhook_url(webhook_url: str) -> str:
    """Mask the secret token segment of a Discord webhook URL for safe logging."""
    cleaned = webhook_url.strip()
    prefix, sep, _token = cleaned.rpartition("/")
    if not sep:
        return "***"
    return f"{prefix}/***"


class DiscordWebhookService:
    """Dispatches non-blocking notifications to the global Discord clips webhook."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        timeout_seconds: float = DISCORD_WEBHOOK_TIMEOUT_SECONDS,
    ) -> None:
        self._settings = settings or get_settings()
        self._timeout_seconds = timeout_seconds

    @property
    def webhook_url(self) -> str:
        """Return trimmed global Discord clips webhook URL from settings."""
        return self._settings.discord_clips_webhook_url.strip()

    @property
    def is_configured(self) -> bool:
        """Return True when DISCORD_CLIPS_WEBHOOK_URL is configured."""
        return bool(self.webhook_url)

    def build_clip_url(self, slug: str) -> str:
        """Build canonical public watch URL for Discord OpenGraph unfurling."""
        return f"{self._settings.frontend_url.rstrip('/')}/c/{slug}"

    def format_clip_message(
        self,
        *,
        author_name: str,
        slug: str,
        game_name: str | None = None,
    ) -> str:
        """Format plain-text Discord message so Discord unfurls /c/[slug] og:video natively."""
        clean_author = author_name.strip() or "Alguém"
        clean_game = game_name.strip() if game_name else ""
        clip_url = self.build_clip_url(slug)
        game_part = f" de **{clean_game}**" if clean_game else ""
        return f"🎬 **{clean_author}** publicou um novo clipe{game_part}: {clip_url}"

    async def dispatch_clip_notification(
        self,
        *,
        author_name: str,
        slug: str,
        game_name: str | None = None,
    ) -> None:
        """Send a non-blocking clip notification to Discord; swallow errors for BackgroundTasks."""
        target_url = self.webhook_url
        if not target_url:
            return

        masked_url = _mask_webhook_url(target_url)
        payload = {
            "username": DISCORD_WEBHOOK_USERNAME,
            "content": self.format_clip_message(
                author_name=author_name,
                slug=slug,
                game_name=game_name,
            ),
        }

        try:
            async with httpx.AsyncClient(timeout=self._timeout_seconds) as client:
                response = await client.post(target_url, json=payload)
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
