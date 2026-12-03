"""SQLAlchemy 2.0 async repository for single-use desktop authorization codes."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.desktop_auth_code import DesktopAuthCode


class DesktopAuthCodeRepository:
    """Data access layer for the desktop_auth_codes table."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def create(
        self,
        *,
        user_id: UUID,
        code_hash: str,
        expires_at: datetime,
    ) -> DesktopAuthCode:
        """Persist a new hashed single-use desktop authorization code."""
        record = DesktopAuthCode(
            user_id=user_id,
            code_hash=code_hash,
            expires_at=expires_at,
        )
        self._session.add(record)
        await self._session.flush()
        return record

    async def get_by_code_hash(self, code_hash: str) -> DesktopAuthCode | None:
        """Fetch a desktop authorization code record by its SHA-256 hash."""
        stmt = select(DesktopAuthCode).where(DesktopAuthCode.code_hash == code_hash)
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def consume_atomic(
        self,
        code_hash: str,
        *,
        now: datetime,
    ) -> DesktopAuthCode | None:
        """Atomically mark an unused, unexpired desktop code as consumed."""
        stmt = (
            update(DesktopAuthCode)
            .where(
                DesktopAuthCode.code_hash == code_hash,
                DesktopAuthCode.used_at.is_(None),
                DesktopAuthCode.expires_at > now,
            )
            .values(used_at=now)
            .returning(DesktopAuthCode)
        )
        result = await self._session.execute(stmt)
        record = result.scalar_one_or_none()
        await self._session.flush()
        return record
