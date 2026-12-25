"""Read and deactivate draft end users in short PostgreSQL transactions."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import String, cast, exists, select, update
from sqlalchemy.orm import Session, sessionmaker

from src.application.ports.draft_data import DraftDataRepository
from src.models import EndUser, User


def _draft_conditions() -> tuple[object, ...]:
    """An active end user whose ``other_id`` matches a host ``users.id``."""

    return (
        EndUser.is_active.is_(True),
        exists(
            select(1)
            .select_from(User)
            .where(cast(User.id, String) == EndUser.other_id)
        ).correlate(EndUser),
    )


class PostgresDraftDataRepository(DraftDataRepository):
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    def candidate_page(self, after: UUID | None, limit: int) -> list[UUID]:
        query = (
            select(EndUser.id)
            .where(*_draft_conditions())
            .order_by(EndUser.id.asc())
        )
        if after is not None:
            query = query.where(EndUser.id > after)
        query = query.limit(limit)
        with self._sessions() as session:
            return list(session.execute(query).scalars())

    def deactivate_candidate(self, end_user_id: UUID) -> bool:
        # API parity: the legacy batch UPDATE filtered only by id and
        # is_active; candidate eligibility was settled by the initial scan.
        statement = (
            update(EndUser)
            .where(EndUser.id == end_user_id, EndUser.is_active.is_(True))
            .values(is_active=False, memory_count=0)
            .execution_options(synchronize_session=False)
        )
        with self._sessions.begin() as session:
            return bool(session.execute(statement).rowcount)
