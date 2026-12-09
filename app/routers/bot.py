"""Discord bot service-to-service HTTP router (/api/v1/bot)."""

from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import Settings, get_settings
from app.core.database import get_db
from app.core.dependencies import verify_bot_api_key
from app.schemas.bot import BotRecentViewsResponse
from app.services.bot_service import BotService
from app.services.storage_service import StorageService

router = APIRouter(prefix="/bot", tags=["Bot"])


def get_storage_service(settings: Settings = Depends(get_settings)) -> StorageService:
    """Provide StorageService dependency."""
    return StorageService(settings=settings)


def get_bot_service(
    session: AsyncSession = Depends(get_db),
    storage_service: StorageService = Depends(get_storage_service),
) -> BotService:
    """Provide BotService dependency."""
    return BotService(session=session, storage_service=storage_service)


@router.get(
    "/users/{discord_id}/recent-views",
    response_model=BotRecentViewsResponse,
    dependencies=[Depends(verify_bot_api_key)],
    summary="Retorna os últimos clipes assistidos por um usuário vinculado pelo Discord ID",
)
async def get_user_recent_views(
    discord_id: str,
    bot_service: Annotated[BotService, Depends(get_bot_service)],
    limit: Annotated[int, Query(ge=1, le=10)] = 10,
) -> BotRecentViewsResponse:
    """Return up to 10 distinct ready clips recently watched by a linked Discord user."""
    return await bot_service.get_recent_views_by_discord_id(discord_id, limit=limit)
