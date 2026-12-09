"""FastAPI authentication and authorization dependencies."""

import secrets
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, status
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.core.exceptions import AppError
from app.core.security import (
    ADMIN_STEP_UP_DEFAULT_ERROR_MSG,
    ADMIN_STEP_UP_REQUIRED_CODE,
    TokenType,
    decode_admin_step_up_token,
    decode_jwt_token,
)
from app.models.user import User
from app.repositories.user_repository import UserRepository
from app.services.discord_webhook_service import DiscordWebhookService

ADMIN_STEP_UP_HEADER = "X-Admin-Step-Up"

_bearer_scheme = HTTPBearer(auto_error=False)


def _invalid_token_error() -> AppError:
    """Create standardized 401 error for invalid or revoked access tokens."""
    return AppError(
        status_code=status.HTTP_401_UNAUTHORIZED,
        code="INVALID_TOKEN",
        message="Token de autenticação inválido ou revogado.",
    )


async def _resolve_user_from_credentials(
    credentials: HTTPAuthorizationCredentials,
    session: AsyncSession,
    settings: Settings,
) -> User:
    """Decode Bearer JWT and return active User or raise 401 INVALID_TOKEN."""
    if credentials.scheme.lower() != "bearer" or not credentials.credentials:
        raise _invalid_token_error()

    payload = decode_jwt_token(
        credentials.credentials,
        expected_type=TokenType.ACCESS,
        settings=settings,
    )

    try:
        user_id = UUID(str(payload["sub"]))
    except ValueError as exc:
        raise _invalid_token_error() from exc

    user = await UserRepository(session).get_by_id(user_id)
    if user is None or not user.is_active:
        raise _invalid_token_error()

    return user


async def get_current_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    session: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> User:
    """Resolve and validate the authenticated user from a Bearer access JWT."""
    if credentials is None:
        raise _invalid_token_error()
    return await _resolve_user_from_credentials(credentials, session, settings)


async def get_optional_user(
    credentials: HTTPAuthorizationCredentials | None = Depends(_bearer_scheme),
    session: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_settings),
) -> User | None:
    """Return authenticated User if Bearer header is present, or None for anonymous."""
    if credentials is None:
        return None
    return await _resolve_user_from_credentials(credentials, session, settings)


def get_verified_user(
    current_user: User = Depends(get_current_user),
) -> User:
    """Ensure the authenticated user has verified their e-mail address."""
    if not current_user.is_email_verified:
        raise AppError(
            status_code=status.HTTP_403_FORBIDDEN,
            code="EMAIL_NOT_VERIFIED",
            message="Confirme seu endereço de e-mail antes de realizar esta ação.",
        )
    return current_user


def get_admin_user(
    current_user: User = Depends(get_current_user),
) -> User:
    """Ensure the authenticated active user holds administrator privileges."""
    if not current_user.is_admin:
        raise AppError(
            status_code=status.HTTP_403_FORBIDDEN,
            code="FORBIDDEN",
            message="Acesso restrito a administradores.",
        )
    return current_user


def require_admin_step_up(
    admin_user: Annotated[User, Depends(get_admin_user)],
    settings: Annotated[Settings, Depends(get_settings)],
    x_admin_step_up: Annotated[str | None, Header(alias=ADMIN_STEP_UP_HEADER)] = None,
) -> User:
    """Ensure the authenticated admin presents a valid 30s 2FA step-up JWT."""
    if not x_admin_step_up:
        raise AppError(
            status_code=status.HTTP_403_FORBIDDEN,
            code=ADMIN_STEP_UP_REQUIRED_CODE,
            message=ADMIN_STEP_UP_DEFAULT_ERROR_MSG,
        )

    decode_admin_step_up_token(
        x_admin_step_up,
        expected_user_id=admin_user.id,
        settings=settings,
        error_message=ADMIN_STEP_UP_DEFAULT_ERROR_MSG,
    )
    return admin_user


def verify_bot_api_key(
    x_bot_api_key: str | None = Header(default=None, alias="X-Bot-Api-Key"),
    settings: Settings = Depends(get_settings),
) -> None:
    """Validate shared service-to-service API key for Discord bot endpoints."""
    configured_key = settings.bot_api_key.get_secret_value().strip()
    if not configured_key:
        raise AppError(
            status_code=status.HTTP_403_FORBIDDEN,
            code="FORBIDDEN",
            message="A integração com o bot não está configurada neste ambiente.",
        )
    if not x_bot_api_key or not secrets.compare_digest(
        x_bot_api_key.strip(),
        configured_key,
    ):
        raise AppError(
            status_code=status.HTTP_401_UNAUTHORIZED,
            code="INVALID_TOKEN",
            message="Chave de API do bot ausente ou inválida.",
        )


def get_discord_webhook_service(
    settings: Settings = Depends(get_settings),
) -> DiscordWebhookService:
    """Provide DiscordWebhookService dependency."""
    return DiscordWebhookService(settings=settings)
