"""SQLAlchemy 2.0 async repository for ClipReport persistence and moderation queries."""

from datetime import datetime
from uuid import UUID

from sqlalchemy import func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.models.clip import Clip
from app.models.report import ClipReport


class ReportRepository:
    """Data access layer for clip_reports."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    @staticmethod
    def _detail_load_options() -> tuple[object, ...]:
        return (
            joinedload(ClipReport.reporter),
            joinedload(ClipReport.reviewed_by),
            joinedload(ClipReport.clip).joinedload(Clip.author),
        )

    async def has_pending_report(self, *, reporter_id: UUID, clip_id: UUID) -> bool:
        """Return True if the user already has a pending report for the given clip."""
        stmt = select(ClipReport.id).where(
            ClipReport.reporter_id == reporter_id,
            ClipReport.clip_id == clip_id,
            ClipReport.status == "pending",
        )
        result = await self._session.execute(stmt.limit(1))
        return result.scalar_one_or_none() is not None

    async def create(
        self,
        *,
        clip_id: UUID,
        reporter_id: UUID,
        clip_title_snapshot: str,
        clip_slug_snapshot: str,
        reason: str,
        description: str | None,
    ) -> ClipReport:
        """Insert a new pending clip report and flush to populate DB defaults."""
        report = ClipReport(
            clip_id=clip_id,
            reporter_id=reporter_id,
            clip_title_snapshot=clip_title_snapshot,
            clip_slug_snapshot=clip_slug_snapshot,
            reason=reason,
            description=description,
            status="pending",
        )
        self._session.add(report)
        await self._session.flush()
        return report

    async def get_by_id(self, report_id: UUID) -> ClipReport | None:
        """Fetch a single report with reporter, reviewer, and clip/author eager-loaded."""
        stmt = (
            select(ClipReport)
            .options(*self._detail_load_options())
            .where(ClipReport.id == report_id)
        )
        result = await self._session.execute(stmt)
        return result.scalar_one_or_none()

    async def list_reports(
        self,
        *,
        status_filter: str = "pending",
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[ClipReport], int]:
        """List moderation reports paginated and ordered from newest to oldest."""
        count_stmt = select(func.count(ClipReport.id))
        items_stmt = select(ClipReport).options(*self._detail_load_options())

        if status_filter != "all":
            count_stmt = count_stmt.where(ClipReport.status == status_filter)
            items_stmt = items_stmt.where(ClipReport.status == status_filter)

        total = int((await self._session.execute(count_stmt)).scalar_one())
        if total == 0:
            return [], 0

        offset = (page - 1) * page_size
        items_stmt = (
            items_stmt.order_by(ClipReport.created_at.desc()).offset(offset).limit(page_size)
        )
        items = list((await self._session.execute(items_stmt)).scalars().all())
        return items, total

    async def resolve_pending_for_clip(
        self,
        clip_id: UUID,
        *,
        reviewed_by_id: UUID,
        resolution_note: str | None,
        resolved_at: datetime,
    ) -> int:
        """Resolve all pending reports referencing the given clip within the current transaction."""
        stmt = (
            update(ClipReport)
            .where(ClipReport.clip_id == clip_id, ClipReport.status == "pending")
            .values(
                status="resolved",
                reviewed_by_id=reviewed_by_id,
                resolution_note=resolution_note,
                resolved_at=resolved_at,
                updated_at=resolved_at,
            )
            .returning(ClipReport.id)
        )
        rows = (await self._session.execute(stmt)).all()
        await self._session.flush()
        return len(rows)

    async def count_pending_total(self) -> int:
        """Return total number of pending clip reports across the platform."""
        stmt = select(func.count(ClipReport.id)).where(ClipReport.status == "pending")
        return int((await self._session.execute(stmt)).scalar_one())

    async def count_pending_by_clip_ids(self, clip_ids: list[UUID]) -> dict[UUID, int]:
        """Batch-count pending reports grouped by clip_id (avoids N+1 queries)."""
        if not clip_ids:
            return {}
        stmt = (
            select(ClipReport.clip_id, func.count(ClipReport.id))
            .where(
                ClipReport.clip_id.in_(clip_ids),
                ClipReport.status == "pending",
            )
            .group_by(ClipReport.clip_id)
        )
        rows = (await self._session.execute(stmt)).all()
        return {row[0]: int(row[1]) for row in rows if row[0] is not None}

    async def count_reports_against_user_ids(self, user_ids: list[UUID]) -> dict[UUID, int]:
        """Batch-count reports filed against clips owned by each user_id (avoids N+1)."""
        if not user_ids:
            return {}
        stmt = (
            select(Clip.user_id, func.count(ClipReport.id))
            .join(Clip, Clip.id == ClipReport.clip_id)
            .where(Clip.user_id.in_(user_ids))
            .group_by(Clip.user_id)
        )
        rows = (await self._session.execute(stmt)).all()
        return {row[0]: int(row[1]) for row in rows}

    async def list_user_reports(
        self,
        user_id: UUID,
        *,
        direction: str,
        status_filter: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[ClipReport], int]:
        """List reports made by or received on clips owned by user_id, newest first (no N+1)."""
        if direction == "made":
            count_stmt = select(func.count(ClipReport.id)).where(ClipReport.reporter_id == user_id)
            items_stmt = (
                select(ClipReport)
                .options(joinedload(ClipReport.clip).joinedload(Clip.author))
                .where(ClipReport.reporter_id == user_id)
            )
        else:
            count_stmt = (
                select(func.count(ClipReport.id))
                .join(Clip, Clip.id == ClipReport.clip_id)
                .where(Clip.user_id == user_id)
            )
            items_stmt = (
                select(ClipReport)
                .join(Clip, Clip.id == ClipReport.clip_id)
                .options(joinedload(ClipReport.reporter), joinedload(ClipReport.clip))
                .where(Clip.user_id == user_id)
            )

        if status_filter is not None:
            count_stmt = count_stmt.where(ClipReport.status == status_filter)
            items_stmt = items_stmt.where(ClipReport.status == status_filter)

        total = int((await self._session.execute(count_stmt)).scalar_one())
        if total == 0:
            return [], 0

        offset = (page - 1) * page_size
        items_stmt = (
            items_stmt.order_by(ClipReport.created_at.desc()).offset(offset).limit(page_size)
        )
        items = list((await self._session.execute(items_stmt)).scalars().all())
        return items, total
