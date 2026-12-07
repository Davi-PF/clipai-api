"""Unit tests for Discord webhook anti-SSRF validator, service, and video dimensions."""

from typing import Any
from unittest.mock import AsyncMock, patch

import httpx
import pytest

from app.core.config import Settings
from app.core.exceptions import AppError
from app.core.validators import mask_discord_webhook_url, validate_discord_webhook_url
from app.schemas.clip import extract_video_dimensions
from app.services.discord_webhook_service import (
    DISCORD_WEBHOOK_TEST_MESSAGE,
    DISCORD_WEBHOOK_USERNAME,
    DiscordWebhookService,
)

_VALID_DISCORD_URL = "https://discord.com/api/webhooks/123456789012345678/abcDEF_123-xyz"
_VALID_DISCORDAPP_URL = "https://discordapp.com/api/webhooks/987654321098765432/token_XYZ-99"


def test_validate_discord_webhook_url_accepts_official_urls_and_normalizes_blanks() -> None:
    """Allow official discord.com/discordapp.com webhook URLs and normalize blanks to None."""
    assert validate_discord_webhook_url(None) is None
    assert validate_discord_webhook_url("") is None
    assert validate_discord_webhook_url("   ") is None
    assert validate_discord_webhook_url(f"  {_VALID_DISCORD_URL}  ") == _VALID_DISCORD_URL
    assert validate_discord_webhook_url(_VALID_DISCORDAPP_URL) == _VALID_DISCORDAPP_URL


@pytest.mark.parametrize(
    "invalid_url",
    [
        "http://discord.com/api/webhooks/123456/token",
        "https://evil.com/api/webhooks/123456/token",
        "https://127.0.0.1/api/webhooks/123456/token",
        "http://169.254.169.254/latest/meta-data/",
        "https://localhost/api/webhooks/123456/token",
        "https://discord.com/api/webhooks/123456/token?wait=true",
        "https://discord.com/api/webhooks/123456/token#frag",
        "https://discord.com/api/webhooks/not-digits/token",
        "https://discord.com/api/webhooks/123456/../token",
        "https://discord.com/api/webhooks/123456/tok\nen",
        f"https://discord.com/api/webhooks/123456/{'a' * 500}",
    ],
)
def test_validate_discord_webhook_url_rejects_ssrf_and_malformed_inputs(
    invalid_url: str,
) -> None:
    """Reject non-HTTPS, non-Discord hosts, loopback/metadata IPs, and malformed paths."""
    with pytest.raises(ValueError):
        validate_discord_webhook_url(invalid_url)


def test_mask_discord_webhook_url_hides_secret_token() -> None:
    """Mask webhook token suffix for safe server logs."""
    masked = mask_discord_webhook_url(_VALID_DISCORD_URL)
    assert masked == "https://discord.com/api/webhooks/123456789012345678/***"
    assert "abcDEF_123-xyz" not in masked
    assert mask_discord_webhook_url("invalid-no-slash") == "***"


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


async def test_send_test_message_success_and_payload_contract(test_settings: Settings) -> None:
    """Send test ping with 5s timeout, CLIPAÍ username, and no embeds."""
    service = DiscordWebhookService(settings=test_settings)
    cm, calls = _make_async_client_mock(status_code=204)

    with patch("app.services.discord_webhook_service.httpx.AsyncClient", return_value=cm) as cls:
        await service.send_test_message(_VALID_DISCORD_URL)

    cls.assert_called_once_with(timeout=5.0)
    assert len(calls) == 1
    assert calls[0]["url"] == _VALID_DISCORD_URL
    assert calls[0]["json"] == {
        "username": DISCORD_WEBHOOK_USERNAME,
        "content": DISCORD_WEBHOOK_TEST_MESSAGE,
    }
    assert "embeds" not in calls[0]["json"]


async def test_send_test_message_error_handling(test_settings: Settings) -> None:
    """Map invalid URLs, Discord 4xx/429/5xx responses, timeouts, and network errors cleanly."""
    service = DiscordWebhookService(settings=test_settings)

    with pytest.raises(AppError) as bad_url_exc:
        await service.send_test_message("https://evil.com/hook")
    assert bad_url_exc.value.status_code == 400
    assert bad_url_exc.value.code == "BAD_REQUEST"

    with pytest.raises(AppError) as blank_exc:
        await service.send_test_message("   ")
    assert blank_exc.value.status_code == 400

    cm_404, _ = _make_async_client_mock(status_code=404)
    with (
        patch("app.services.discord_webhook_service.httpx.AsyncClient", return_value=cm_404),
        pytest.raises(AppError) as exc_404,
    ):
        await service.send_test_message(_VALID_DISCORD_URL)
    assert exc_404.value.status_code == 400
    assert exc_404.value.code == "DISCORD_WEBHOOK_FAILED"

    cm_429, _ = _make_async_client_mock(status_code=429)
    with (
        patch("app.services.discord_webhook_service.httpx.AsyncClient", return_value=cm_429),
        pytest.raises(AppError) as exc_429,
    ):
        await service.send_test_message(_VALID_DISCORD_URL)
    assert exc_429.value.status_code == 502
    assert exc_429.value.code == "DISCORD_WEBHOOK_FAILED"

    cm_500, _ = _make_async_client_mock(status_code=500)
    with (
        patch("app.services.discord_webhook_service.httpx.AsyncClient", return_value=cm_500),
        pytest.raises(AppError) as exc_500,
    ):
        await service.send_test_message(_VALID_DISCORD_URL)
    assert exc_500.value.status_code == 502
    assert exc_500.value.code == "DISCORD_WEBHOOK_FAILED"

    cm_timeout, _ = _make_async_client_mock(side_effect=httpx.TimeoutException("timeout"))
    with (
        patch("app.services.discord_webhook_service.httpx.AsyncClient", return_value=cm_timeout),
        pytest.raises(AppError) as exc_timeout,
    ):
        await service.send_test_message(_VALID_DISCORD_URL)
    assert exc_timeout.value.status_code == 502
    assert exc_timeout.value.code == "DISCORD_WEBHOOK_FAILED"

    cm_net, _ = _make_async_client_mock(side_effect=httpx.ConnectError("dns fail"))
    with (
        patch("app.services.discord_webhook_service.httpx.AsyncClient", return_value=cm_net),
        pytest.raises(AppError) as exc_net,
    ):
        await service.send_test_message(_VALID_DISCORD_URL)
    assert exc_net.value.status_code == 502
    assert exc_net.value.code == "DISCORD_WEBHOOK_FAILED"


async def test_dispatch_clip_notification_formatting_and_silent_failures(
    test_settings: Settings,
) -> None:
    """Format content-only payloads (without embeds) and swallow errors in background tasks."""
    service = DiscordWebhookService(settings=test_settings)
    cm, calls = _make_async_client_mock(status_code=204)

    with patch("app.services.discord_webhook_service.httpx.AsyncClient", return_value=cm):
        await service.dispatch_clip_notification(
            webhook_url=_VALID_DISCORD_URL,
            author_name="FalleN",
            slug="abc123",
            game_name="CS2",
        )
        await service.dispatch_clip_notification(
            webhook_url=_VALID_DISCORD_URL,
            author_name="FalleN",
            slug="xyz789",
            game_name=None,
        )
        await service.dispatch_clip_notification(
            webhook_url=_VALID_DISCORD_URL,
            author_name="FalleN",
            slug="col456",
            game_name="Valorant",
            collection_title="Clutches 2026",
        )

    assert len(calls) == 3
    assert calls[0]["json"] == {
        "username": "CLIPAÍ",
        "content": "🎬 **FalleN** publicou um novo clipe de **CS2**: http://localhost:3000/c/abc123",
    }
    assert calls[1]["json"] == {
        "username": "CLIPAÍ",
        "content": "🎬 **FalleN** publicou um novo clipe: http://localhost:3000/c/xyz789",
    }
    assert calls[2]["json"] == {
        "username": "CLIPAÍ",
        "content": (
            "🎬 **FalleN** adicionou um clipe de **Valorant** na coleção **Clutches 2026**: "
            "http://localhost:3000/c/col456"
        ),
    }
    for call in calls:
        assert "embeds" not in call["json"]

    # Silent failure guarantees (invalid URL, 500 response, timeout)
    await service.dispatch_clip_notification(
        webhook_url="https://evil.com/hook",
        author_name="FalleN",
        slug="bad",
    )
    await service.dispatch_clip_notification(
        webhook_url="   ",
        author_name="FalleN",
        slug="blank",
    )

    cm_500, _ = _make_async_client_mock(status_code=500)
    with patch("app.services.discord_webhook_service.httpx.AsyncClient", return_value=cm_500):
        await service.dispatch_clip_notification(
            webhook_url=_VALID_DISCORD_URL,
            author_name="FalleN",
            slug="err500",
        )

    cm_timeout, _ = _make_async_client_mock(side_effect=httpx.TimeoutException("timeout"))
    with patch("app.services.discord_webhook_service.httpx.AsyncClient", return_value=cm_timeout):
        await service.dispatch_clip_notification(
            webhook_url=_VALID_DISCORD_URL,
            author_name="FalleN",
            slug="timeout",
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
