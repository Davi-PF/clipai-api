"""Unit tests for global DiscordWebhookService and public video dimension extraction."""

from typing import Any
from unittest.mock import AsyncMock, patch

import httpx

from app.core.config import Settings
from app.schemas.clip import extract_video_dimensions
from app.services.discord_webhook_service import (
    DISCORD_WEBHOOK_USERNAME,
    DiscordWebhookService,
    _mask_webhook_url,
)

_GLOBAL_DISCORD_URL = "https://discord.com/api/webhooks/123456789012345678/abcDEF_123-xyz"


def test_mask_webhook_url_hides_secret_token() -> None:
    """Mask webhook token suffix for safe server logs."""
    masked = _mask_webhook_url(_GLOBAL_DISCORD_URL)
    assert masked == "https://discord.com/api/webhooks/123456789012345678/***"
    assert "abcDEF_123-xyz" not in masked
    assert _mask_webhook_url("invalid-no-slash") == "***"


def _make_async_client_mock(
    *,
    status_code: int = 204,
    side_effect: Exception | None = None,
) -> tuple[AsyncMock, list[dict[str, Any]]]:
    calls: list[dict[str, Any]] = []
    client_instance = AsyncMock()

    async def _post(url: str, *, json: dict[str, Any]) -> httpx.Response:
        calls.append({"url": url, "json": json})
        if side_effect is not None:
            raise side_effect
        return httpx.Response(status_code=status_code, request=httpx.Request("POST", url))

    client_instance.post = AsyncMock(side_effect=_post)
    cm = AsyncMock()
    cm.__aenter__.return_value = client_instance
    cm.__aexit__.return_value = None
    return cm, calls


async def test_dispatch_clip_notification_skips_when_unconfigured(
    test_settings: Settings,
) -> None:
    """Skip HTTP request silently when DISCORD_CLIPS_WEBHOOK_URL is empty or blank."""
    unconfigured = test_settings.model_copy(update={"discord_clips_webhook_url": "   "})
    service = DiscordWebhookService(settings=unconfigured)
    assert service.is_configured is False

    cm, calls = _make_async_client_mock(status_code=204)
    with patch("app.services.discord_webhook_service.httpx.AsyncClient", return_value=cm) as cls:
        await service.dispatch_clip_notification(
            author_name="FalleN",
            slug="abc123",
            game_name="CS2",
        )

    cls.assert_not_called()
    assert calls == []


async def test_dispatch_clip_notification_formatting_and_silent_failures(
    test_settings: Settings,
) -> None:
    """Send content-only payload (no embeds) with 5s timeout and swallow network/HTTP errors."""
    configured = test_settings.model_copy(
        update={"discord_clips_webhook_url": f"  {_GLOBAL_DISCORD_URL}  "}
    )
    service = DiscordWebhookService(settings=configured)
    assert service.is_configured is True

    cm, calls = _make_async_client_mock(status_code=204)
    with patch("app.services.discord_webhook_service.httpx.AsyncClient", return_value=cm) as cls:
        await service.dispatch_clip_notification(
            author_name="FalleN",
            slug="abc123",
            game_name="CS2",
        )
        await service.dispatch_clip_notification(
            author_name="FalleN",
            slug="xyz789",
            game_name=None,
        )

    assert cls.call_count == 2
    cls.assert_called_with(timeout=5.0)
    assert len(calls) == 2
    assert calls[0]["url"] == _GLOBAL_DISCORD_URL
    assert calls[0]["json"] == {
        "username": DISCORD_WEBHOOK_USERNAME,
        "content": "🎬 **FalleN** publicou um novo clipe de **CS2**: http://localhost:3000/c/abc123",
    }
    assert calls[1]["json"] == {
        "username": DISCORD_WEBHOOK_USERNAME,
        "content": "🎬 **FalleN** publicou um novo clipe: http://localhost:3000/c/xyz789",
    }
    for call in calls:
        assert "embeds" not in call["json"]

    # Silent failure guarantees (404, 500, timeout, connect error)
    for err_cm in (
        _make_async_client_mock(status_code=404)[0],
        _make_async_client_mock(status_code=500)[0],
        _make_async_client_mock(side_effect=httpx.TimeoutException("timeout"))[0],
        _make_async_client_mock(side_effect=httpx.ConnectError("dns fail"))[0],
    ):
        with patch("app.services.discord_webhook_service.httpx.AsyncClient", return_value=err_cm):
            await service.dispatch_clip_notification(
                author_name="FalleN",
                slug="err",
            )


def test_extract_video_dimensions_supports_numeric_and_resolution_strings() -> None:
    """Extract horizontal/vertical dimensions safely without leaking defaults."""
    assert extract_video_dimensions({"width": 1920, "height": 1080}) == (1920, 1080)
    assert extract_video_dimensions({"width": 1080, "height": 1920}) == (1080, 1920)
    assert extract_video_dimensions({"resolution": "1920x1080"}) == (1920, 1080)
    assert extract_video_dimensions({"resolution": "1080\u00d71920"}) == (1080, 1920)
    assert extract_video_dimensions({"resolution_label": "1280x720"}) == (1280, 720)
    assert extract_video_dimensions({"width": "1920", "height": "1080"}) == (1920, 1080)
    assert extract_video_dimensions({}) == (None, None)
    assert extract_video_dimensions(None) == (None, None)
    assert extract_video_dimensions({"width": True, "height": 0}) == (None, None)
