"""Read and soft-delete expired temporary end users in short sessions."""

from __future__ import annotations

from datetime import datetime, timedelta
from uuid import UUID

from sqlalchemy import or_, select, text, update
from sqlalchemy.orm import Session, sessionmaker

from src.application.ports.expired_end_user import ExpiredEndUserRepository
from src.models import EndUser, Workspace


class PostgresExpiredEndUserRepository(ExpiredEndUserRepository):
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    def expired_temporary_ids(self, now: datetime) -> list[UUID]:
        candidates: list[tuple[UUID, datetime]] = []
        with self._sessions() as session:
            retention_workspaces = session.execute(
                select(Workspace.id, Workspace.retention_days).where(
                    Workspace.retention_days.is_not(None)
                )
            ).all()
            for workspace_id, retention_days in retention_workspaces:
                cutoff_time = now - timedelta(days=retention_days)
                rows = session.execute(
                    select(EndUser.id, EndUser.write_time)
                    .where(
                        EndUser.workspace_id == workspace_id,
                        EndUser.is_active.is_(True),
                        EndUser.identity_status == "temporary",
                        EndUser.write_time.is_not(None),
                        EndUser.write_time < cutoff_time,
                        or_(
                            EndUser.grace_period_until.is_(None),
                            EndUser.grace_period_until < now,
                        ),
                    )
                    .order_by(EndUser.write_time.asc(), EndUser.id.asc())
                ).all()
                candidates.extend((row_id, write_time) for row_id, write_time in rows)
        candidates.sort(key=lambda candidate: (candidate[1], candidate[0].int))
        return [end_user_id for end_user_id, _ in candidates]

    def is_expired_temporary(self, end_user_id: UUID, now: datetime) -> bool:
        expires_at = EndUser.write_time + (
            Workspace.retention_days * text("INTERVAL '1 day'")
        )
        statement = (
            select(EndUser.id)
            .join(Workspace, Workspace.id == EndUser.workspace_id)
            .where(
                EndUser.id == end_user_id,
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
            .limit(1)
        )
        with self._sessions() as session:
            return session.execute(statement).scalar_one_or_none() is not None

    def soft_delete(self, end_user_id: UUID) -> bool:
        statement = (
            update(EndUser)
            .where(EndUser.id == end_user_id, EndUser.is_active.is_(True))
            .values(is_active=False)
            .execution_options(synchronize_session=False)
        )
        with self._sessions.begin() as session:
            result = session.execute(statement)
            return bool(result.rowcount)
