"""SQLAlchemy 2.0 async repository for global admin dashboard, analytics, and moderation."""

from dataclasses import dataclass
from datetime import date, datetime
from typing import Any
from uuid import UUID

from sqlalchemy import case, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import joinedload

from app.models.clip import Clip, ClipFavorite, ClipLike, ClipView
from app.models.collection import Collection
from app.models.game import Game
from app.models.report import ClipReport
from app.models.telemetry import ClipWatchSession
from app.models.user import User


def _escape_like_term(term: str) -> str:
    """Escape SQL LIKE wildcard characters using backslash as the escape character."""
    return term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


@dataclass(frozen=True, slots=True)
class UsersOverviewStats:
    """Aggregated user counts from a single SQL query."""

    total: int
    active: int
    suspended: int
    verified: int
    with_2fa: int
    with_discord: int
    new_last_24h: int


@dataclass(frozen=True, slots=True)
class ClipsOverviewStats:
    """Aggregated clip status and storage metrics from a single SQL query."""

    total: int
    ready: int
    pending_upload: int
    failed: int
    new_last_24h: int
    total_storage_bytes: int


@dataclass(frozen=True, slots=True)
class PlatformSummaryStats:
    """Global platform summary metrics for a given analytics window."""

    new_users: int
    new_clips: int
    total_views: int
    total_likes: int
    total_favorites: int
    avg_retention_pct: float
    completion_rate_pct: float


@dataclass(frozen=True, slots=True)
class PlatformGameStat:
    """SQL-aggregated game ranking metrics across the platform."""

    game_id: UUID | None
    game_name: str
    clips_count: int
    total_views: int
    avg_retention_pct: float


@dataclass(frozen=True, slots=True)
class TopCreatorStat:
    """SQL-aggregated creator performance paired with the User ORM model."""

    user: User
    clips_count: int
    total_views: int
    total_likes: int


@dataclass(frozen=True, slots=True)
class UserMetricsStats:
    """SQL-aggregated profile metrics for a single user account."""

    clips_count: int
    total_views: int
    total_likes_received: int
    total_favorites_received: int
    collections_count: int
    storage_bytes: int
    total_duration_seconds: float
    last_clip_at: datetime | None
    reports_made_count: int
    reports_received_count: int
    reports_received_pending_count: int


class AdminRepository:
    """Data access layer for platform-wide admin KPIs, analytics, clips, and users."""

    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def get_users_overview(self, *, since_24h: datetime) -> UsersOverviewStats:
        """Compute all user overview KPIs in a single aggregate SQL query."""
        stmt = select(
            func.count(User.id),
            func.coalesce(func.sum(case((User.is_active.is_(True), 1), else_=0)), 0),
            func.coalesce(func.sum(case((User.is_active.is_(False), 1), else_=0)), 0),
            func.coalesce(func.sum(case((User.is_email_verified.is_(True), 1), else_=0)), 0),
            func.coalesce(func.sum(case((User.is_2fa_enabled.is_(True), 1), else_=0)), 0),
            func.coalesce(func.sum(case((User.discord_id.is_not(None), 1), else_=0)), 0),
            func.coalesce(func.sum(case((User.created_at >= since_24h, 1), else_=0)), 0),
        )
        row = (await self._session.execute(stmt)).one()
        return UsersOverviewStats(
            total=int(row[0] or 0),
            active=int(row[1] or 0),
            suspended=int(row[2] or 0),
            verified=int(row[3] or 0),
            with_2fa=int(row[4] or 0),
            with_discord=int(row[5] or 0),
            new_last_24h=int(row[6] or 0),
        )

    async def get_clips_overview(self, *, since_24h: datetime) -> ClipsOverviewStats:
        """Compute all clip status and storage KPIs in a single aggregate SQL query."""
        stmt = select(
            func.count(Clip.id),
            func.coalesce(func.sum(case((Clip.status == "ready", 1), else_=0)), 0),
            func.coalesce(func.sum(case((Clip.status == "pending_upload", 1), else_=0)), 0),
            func.coalesce(func.sum(case((Clip.status == "failed", 1), else_=0)), 0),
            func.coalesce(func.sum(case((Clip.created_at >= since_24h, 1), else_=0)), 0),
            func.coalesce(func.sum(Clip.file_size_bytes), 0),
        )
        row = (await self._session.execute(stmt)).one()
        return ClipsOverviewStats(
            total=int(row[0] or 0),
            ready=int(row[1] or 0),
            pending_upload=int(row[2] or 0),
            failed=int(row[3] or 0),
            new_last_24h=int(row[4] or 0),
            total_storage_bytes=int(row[5] or 0),
        )

    async def get_platform_summary(self, *, since: datetime | None) -> PlatformSummaryStats:
        """Aggregate global new users/clips, engagement counts, and retention rates."""
        users_stmt = select(func.count(User.id))
        clips_stmt = select(func.count(Clip.id)).where(Clip.status == "ready")
        if since is not None:
            users_stmt = users_stmt.where(User.created_at >= since)
            clips_stmt = clips_stmt.where(Clip.created_at >= since)

        new_users = int((await self._session.execute(users_stmt)).scalar_one())
        new_clips = int((await self._session.execute(clips_stmt)).scalar_one())
        total_views, total_likes, total_favorites = await self._get_engagement_totals(since=since)
        avg_retention, completion_rate = await self._get_retention_totals(since=since)

        return PlatformSummaryStats(
            new_users=new_users,
            new_clips=new_clips,
            total_views=total_views,
            total_likes=total_likes,
            total_favorites=total_favorites,
            avg_retention_pct=avg_retention,
            completion_rate_pct=completion_rate,
        )

    async def get_daily_platform_counts(
        self,
        *,
        since: datetime | None,
    ) -> tuple[dict[date, int], dict[date, int], dict[date, int]]:
        """Aggregate daily UTC counts for new users, ready clips, and view events."""
        users_by_day = await self._count_by_utc_day(User.id, User.created_at, since=since)
        clips_by_day = await self._count_by_utc_day(
            Clip.id,
            Clip.created_at,
            since=since,
            extra_filter=Clip.status == "ready",
        )
        views_by_day = await self._count_by_utc_day(ClipView.id, ClipView.created_at, since=since)
        return users_by_day, clips_by_day, views_by_day

    async def get_game_analytics(self, *, since: datetime | None) -> list[PlatformGameStat]:
        """Aggregate clip count, total views, and average retention grouped by game."""
        sessions_sq_stmt = select(
            ClipWatchSession.clip_id.label("clip_id"),
            func.count(ClipWatchSession.id).label("sessions_count"),
            func.coalesce(func.sum(ClipWatchSession.max_progress_pct), 0).label("sum_progress"),
        ).group_by(ClipWatchSession.clip_id)
        if since is not None:
            sessions_sq_stmt = sessions_sq_stmt.where(ClipWatchSession.created_at >= since)
        sessions_sq = sessions_sq_stmt.subquery()

        stmt = (
            select(
                Clip.game_id,
                Game.name,
                func.count(Clip.id),
                func.coalesce(func.sum(Clip.views_count), 0),
                func.coalesce(func.sum(sessions_sq.c.sessions_count), 0),
                func.coalesce(func.sum(sessions_sq.c.sum_progress), 0),
            )
            .outerjoin(Game, Game.id == Clip.game_id)
            .outerjoin(sessions_sq, sessions_sq.c.clip_id == Clip.id)
            .where(Clip.status == "ready")
            .group_by(Clip.game_id, Game.name)
        )
        if since is not None:
            stmt = stmt.where(Clip.created_at >= since)

        rows = (await self._session.execute(stmt)).all()
        items: list[PlatformGameStat] = []
        for game_id, game_name, clips_count, total_views, sessions_cnt, sum_progress in rows:
            sess = int(sessions_cnt or 0)
            avg_ret = round(int(sum_progress or 0) / sess, 1) if sess > 0 else 0.0
            items.append(
                PlatformGameStat(
                    game_id=game_id,
                    game_name=str(game_name) if game_name else "Sem jogo",
                    clips_count=int(clips_count or 0),
                    total_views=int(total_views or 0),
                    avg_retention_pct=avg_ret,
                )
            )
        items.sort(key=lambda item: (-item.total_views, -item.clips_count, item.game_name.lower()))
        return items

    async def get_top_creators(
        self,
        *,
        since: datetime | None,
        limit: int = 10,
    ) -> list[TopCreatorStat]:
        """Rank top creators by views, likes, and clip count within the given window."""
        clips_count_col = func.count(Clip.id).label("clips_count")
        total_views_col = func.coalesce(func.sum(Clip.views_count), 0).label("total_views")
        total_likes_col = func.coalesce(func.sum(Clip.likes_count), 0).label("total_likes")

        stmt = (
            select(User, clips_count_col, total_views_col, total_likes_col)
            .join(Clip, Clip.user_id == User.id)
            .where(Clip.status == "ready")
            .group_by(User.id)
            .order_by(
                total_views_col.desc(),
                total_likes_col.desc(),
                clips_count_col.desc(),
                User.username.asc(),
            )
            .limit(limit)
        )
        if since is not None:
            stmt = stmt.where(Clip.created_at >= since)

        rows = (await self._session.execute(stmt)).all()
        return [
            TopCreatorStat(
                user=row[0],
                clips_count=int(row[1] or 0),
                total_views=int(row[2] or 0),
                total_likes=int(row[3] or 0),
            )
            for row in rows
        ]

    async def list_clips(
        self,
        *,
        q: str | None = None,
        privacy: str | None = None,
        clip_status: str | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[Clip], int]:
        """List all platform clips for moderation with author and game joined."""
        filters: list[Any] = []
        if q and q.strip():
            pattern = f"%{q.strip()}%"
            filters.append(
                or_(
                    Clip.title.ilike(pattern),
                    Clip.slug.ilike(pattern),
                    Clip.author.has(
                        or_(User.username.ilike(pattern), User.display_name.ilike(pattern))
                    ),
                )
            )
        if privacy:
            filters.append(Clip.privacy == privacy)
        if clip_status:
            filters.append(Clip.status == clip_status)

        count_stmt = select(func.count(Clip.id))
        items_stmt = select(Clip).options(joinedload(Clip.author), joinedload(Clip.game))
        if filters:
            count_stmt = count_stmt.where(*filters)
            items_stmt = items_stmt.where(*filters)

        total = int((await self._session.execute(count_stmt)).scalar_one())
        if total == 0:
            return [], 0

        offset = (page - 1) * page_size
        items_stmt = items_stmt.order_by(Clip.created_at.desc()).offset(offset).limit(page_size)
        items = list((await self._session.execute(items_stmt)).scalars().all())
        return items, total

    async def list_users(
        self,
        *,
        q: str | None = None,
        is_active: bool | None = None,
        page: int = 1,
        page_size: int = 20,
    ) -> tuple[list[User], int]:
        """List platform user accounts with search and active status filter."""
        filters: list[Any] = []
        if q and q.strip():
            pattern = f"%{_escape_like_term(q.strip())}%"
            filters.append(
                or_(
                    User.username.ilike(pattern, escape="\\"),
                    User.display_name.ilike(pattern, escape="\\"),
                    User.email.ilike(pattern, escape="\\"),
                )
            )
        if is_active is not None:
            filters.append(User.is_active.is_(is_active))

        count_stmt = select(func.count(User.id))
        items_stmt = select(User)
        if filters:
            count_stmt = count_stmt.where(*filters)
            items_stmt = items_stmt.where(*filters)

        total = int((await self._session.execute(count_stmt)).scalar_one())
        if total == 0:
            return [], 0

        offset = (page - 1) * page_size
        items_stmt = items_stmt.order_by(User.created_at.desc()).offset(offset).limit(page_size)
        items = list((await self._session.execute(items_stmt)).scalars().all())
        return items, total

    async def count_clips_by_user_ids(self, user_ids: list[UUID]) -> dict[UUID, int]:
        """Batch-count clips owned by each user_id (avoids N+1 queries)."""
        if not user_ids:
            return {}
        stmt = (
            select(Clip.user_id, func.count(Clip.id))
            .where(Clip.user_id.in_(user_ids))
            .group_by(Clip.user_id)
        )
        rows = (await self._session.execute(stmt)).all()
        return {row[0]: int(row[1]) for row in rows}

    async def get_user_metrics(self, user_id: UUID) -> UserMetricsStats:
        """Compute on-demand clip, collection, and report KPIs for a user via SQL aggregates."""
        clips_stmt = select(
            func.count(Clip.id),
            func.coalesce(func.sum(Clip.views_count), 0),
            func.coalesce(func.sum(Clip.likes_count), 0),
            func.coalesce(func.sum(Clip.favorites_count), 0),
            func.coalesce(func.sum(Clip.file_size_bytes), 0),
            func.coalesce(func.sum(Clip.duration_seconds), 0),
            func.max(Clip.created_at),
        ).where(Clip.user_id == user_id)
        clips_row = (await self._session.execute(clips_stmt)).one()

        collections_stmt = select(func.count(Collection.id)).where(Collection.user_id == user_id)
        collections_count = int((await self._session.execute(collections_stmt)).scalar_one() or 0)

        reports_made_stmt = select(func.count(ClipReport.id)).where(
            ClipReport.reporter_id == user_id
        )
        reports_made_count = int((await self._session.execute(reports_made_stmt)).scalar_one() or 0)

        pending_expr = case((ClipReport.status == "pending", 1), else_=0)
        reports_received_stmt = (
            select(
                func.count(ClipReport.id),
                func.coalesce(func.sum(pending_expr), 0),
            )
            .join(Clip, Clip.id == ClipReport.clip_id)
            .where(Clip.user_id == user_id)
        )
        received_row = (await self._session.execute(reports_received_stmt)).one()

        return UserMetricsStats(
            clips_count=int(clips_row[0] or 0),
            total_views=int(clips_row[1] or 0),
            total_likes_received=int(clips_row[2] or 0),
            total_favorites_received=int(clips_row[3] or 0),
            collections_count=collections_count,
            storage_bytes=int(clips_row[4] or 0),
            total_duration_seconds=round(float(clips_row[5] or 0), 2),
            last_clip_at=clips_row[6],
            reports_made_count=reports_made_count,
            reports_received_count=int(received_row[0] or 0),
            reports_received_pending_count=int(received_row[1] or 0),
        )

    async def _get_engagement_totals(self, *, since: datetime | None) -> tuple[int, int, int]:
        if since is None:
            stmt = select(
                func.coalesce(func.sum(Clip.views_count), 0),
                func.coalesce(func.sum(Clip.likes_count), 0),
                func.coalesce(func.sum(Clip.favorites_count), 0),
            ).where(Clip.status == "ready")
            row = (await self._session.execute(stmt)).one()
            return int(row[0] or 0), int(row[1] or 0), int(row[2] or 0)

        views_stmt = select(func.count(ClipView.id)).where(ClipView.created_at >= since)
        likes_stmt = select(func.count()).select_from(ClipLike).where(ClipLike.created_at >= since)
        favs_stmt = (
            select(func.count()).select_from(ClipFavorite).where(ClipFavorite.created_at >= since)
        )
        views = int((await self._session.execute(views_stmt)).scalar_one())
        likes = int((await self._session.execute(likes_stmt)).scalar_one())
        favs = int((await self._session.execute(favs_stmt)).scalar_one())
        return views, likes, favs

    async def _get_retention_totals(self, *, since: datetime | None) -> tuple[float, float]:
        completed_expr = case((ClipWatchSession.completed.is_(True), 1), else_=0)
        stmt = select(
            func.count(ClipWatchSession.id),
            func.coalesce(func.sum(ClipWatchSession.max_progress_pct), 0),
            func.coalesce(func.sum(completed_expr), 0),
        )
        if since is not None:
            stmt = stmt.where(ClipWatchSession.created_at >= since)
        row = (await self._session.execute(stmt)).one()
        total_sessions = int(row[0] or 0)
        if total_sessions == 0:
            return 0.0, 0.0
        avg_retention = round(int(row[1] or 0) / total_sessions, 1)
        completion_rate = round((int(row[2] or 0) / total_sessions) * 100.0, 1)
        return avg_retention, completion_rate

    async def _count_by_utc_day(
        self,
        id_column: Any,
        created_column: Any,
        *,
        since: datetime | None,
        extra_filter: Any = None,
    ) -> dict[date, int]:
        day_expr = func.date(func.timezone("UTC", created_column))
        stmt = (
            select(day_expr.label("day"), func.count(id_column))
            .group_by(day_expr)
            .order_by(day_expr.asc())
        )
        if extra_filter is not None:
            stmt = stmt.where(extra_filter)
        if since is not None:
            stmt = stmt.where(created_column >= since)

        rows = (await self._session.execute(stmt)).all()
        return {
            (day_val.date() if isinstance(day_val, datetime) else day_val): int(cnt or 0)
            for day_val, cnt in rows
        }
