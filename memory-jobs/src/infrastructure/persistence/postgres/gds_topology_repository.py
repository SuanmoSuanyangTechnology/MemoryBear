"""Short read scopes for the original GDS candidate query."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.orm import Session

from src.application.ports.gds_topology import GdsCandidateReader
from src.models.end_user_model import EndUser
from src.models.workspace_model import Workspace


class PostgresGdsCandidateReader(GdsCandidateReader):
    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory

    def active_workspace_ids(self) -> list[UUID]:
        with self._session_factory() as session:
            return list(session.scalars(select(Workspace.id).where(Workspace.is_active.is_(True))))

    def active_user_ids_page(
        self, workspace_id: UUID, active_since: datetime, *, after_id: UUID | None, limit: int
    ) -> list[UUID]:
        statement = select(EndUser.id).where(
            EndUser.workspace_id == workspace_id,
            EndUser.is_active.is_(True),
            EndUser.write_time > active_since,
            EndUser.memory_count > 0,
        )
        if after_id is not None:
            statement = statement.where(EndUser.id > after_id)
        statement = statement.order_by(EndUser.id.asc()).limit(limit)
        with self._session_factory() as session:
            return list(session.scalars(statement))
