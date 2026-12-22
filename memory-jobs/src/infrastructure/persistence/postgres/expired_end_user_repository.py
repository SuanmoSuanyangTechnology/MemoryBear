"""Read and soft-delete expired temporary end users in short sessions."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, exists, or_, select, text, update
from sqlalchemy.orm import Session, sessionmaker

from src.application.ports.expired_end_user import ExpiredEndUserRepository
from src.models import EndUser, Workspace


def _expired_conditions(now: datetime) -> tuple[object, ...]:
    """Shared expiry predicate for candidate pages and the atomic UPDATE."""

    expires_at = EndUser.write_time + (
        Workspace.retention_days * text("INTERVAL '1 day'")
    )
    return (
        EndUser.is_active.is_(True),
        EndUser.identity_status == "temporary",
        EndUser.write_time.is_not(None),
        Workspace.retention_days.is_not(None),
        expires_at < now,
        or_(
            EndUser.grace_period_until.is_(None),
            EndUser.grace_period_until < now,
        ),
    )


class PostgresExpiredEndUserRepository(ExpiredEndUserRepository):
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    def expired_temporary_page(
        self,
        now: datetime,
        after: tuple[datetime, UUID] | None,
        limit: int,
    ) -> list[tuple[UUID, datetime]]:
        query = (
            select(EndUser.id, EndUser.write_time)
            .join(Workspace, Workspace.id == EndUser.workspace_id)
            .where(*_expired_conditions(now))
        )
        if after is not None:
            after_write_time, after_id = after
            query = query.where(
                or_(
                    EndUser.write_time > after_write_time,
                    and_(
                        EndUser.write_time == after_write_time,
                        EndUser.id > after_id,
                    ),
                )
            )
        query = query.order_by(EndUser.write_time.asc(), EndUser.id.asc()).limit(limit)
        with self._sessions() as session:
            return [(row_id, write_time) for row_id, write_time in session.execute(query)]

    def soft_delete_expired(self, end_user_id: UUID, now: datetime) -> bool:
        eligible_workspace = exists().where(
            Workspace.id == EndUser.workspace_id,
            *_expired_conditions(now),
        )
        statement = (
            update(EndUser)
            .where(EndUser.id == end_user_id, eligible_workspace)
            .values(is_active=False)
            .execution_options(synchronize_session=False)
        )
        with self._sessions.begin() as session:
            result = session.execute(statement)
            return bool(result.rowcount)
