"""Strict domain validators (including anti-SSRF URL validation)."""

import re

DISCORD_WEBHOOK_URL_PATTERN = re.compile(
    r"^https://(discord\.com|discordapp\.com)/api/webhooks/\d+/[A-Za-z0-9_-]+\Z"
)
DISCORD_WEBHOOK_URL_MAX_LENGTH = 512


def validate_discord_webhook_url(value: str | None) -> str | None:
    """Validate and normalize an official Discord webhook URL with strict anti-SSRF rules."""
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if len(cleaned) > DISCORD_WEBHOOK_URL_MAX_LENGTH:
        msg = "A URL do webhook do Discord deve ter no máximo 512 caracteres."
        raise ValueError(msg)
    if not DISCORD_WEBHOOK_URL_PATTERN.fullmatch(cleaned):
        msg = (
            "URL de webhook do Discord inválida. "
            "Use o formato oficial https://discord.com/api/webhooks/{id}/{token}."
        )
        raise ValueError(msg)
    return cleaned


def mask_discord_webhook_url(webhook_url: str) -> str:
    """Mask the secret token segment of a Discord webhook URL for safe logging."""
    cleaned = webhook_url.strip()
    prefix, sep, _token = cleaned.rpartition("/")
    if not sep:
        return "***"
    return f"{prefix}/***"
