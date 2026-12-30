"""Read and soft-delete expired temporary end users in short sessions."""

from __future__ import annotations

from datetime import datetime
from uuid import UUID

from sqlalchemy import and_, exists, func, or_, select, text, update
from sqlalchemy.orm import Session, sessionmaker

from src.application.ports.expired_end_user import ExpiredEndUserRepository
from src.models import IDENTITY_STATUS_TEMPORARY, EndUser, Workspace


def _expired_conditions() -> tuple[object, ...]:
    """Shared expiry predicate, evaluated with the database clock."""

    # The columns are naive UTC; pin the database clock to UTC so the
    # comparison stays correct regardless of the session/server TimeZone.
    now = func.timezone("UTC", func.now())
    expires_at = EndUser.write_time + (
        Workspace.retention_days * text("INTERVAL '1 day'")
    )
    return (
        EndUser.is_active.is_(True),
        EndUser.identity_status == IDENTITY_STATUS_TEMPORARY,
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
        after: tuple[datetime, UUID] | None,
        limit: int,
    ) -> list[tuple[UUID, datetime]]:
        query = (
            select(EndUser.id, EndUser.write_time)
            .join(Workspace, Workspace.id == EndUser.workspace_id)
            .where(*_expired_conditions())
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

    def soft_delete_expired(self, end_user_id: UUID) -> bool:
        eligible_workspace = exists(
            select(1)
            .select_from(Workspace)
            .where(
                Workspace.id == EndUser.workspace_id,
                *_expired_conditions(),
            )
            .correlate(EndUser)
        )
        statement = (
            update(EndUser)
            .where(EndUser.id == end_user_id, eligible_workspace)
            .values(is_active=False)
            .returning(EndUser.id)
            .execution_options(synchronize_session=False)
        )
        with self._sessions.begin() as session:
            return session.execute(statement).first() is not None
