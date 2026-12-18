"""PostgreSQL workspace memory counts and append-only snapshots."""

from datetime import datetime
from uuid import UUID, uuid4

from sqlalchemy import func, select
from sqlalchemy.orm import Session, sessionmaker

from src.application.ports.memory_increment import MemoryIncrementRepository, WorkspaceMemoryTotal
from src.domain.shared.clock import utc_now_naive
from src.models import EndUser, MemoryIncrement, Workspace


class PostgresMemoryIncrementRepository(MemoryIncrementRepository):
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    def active_workspace_totals(self) -> list[WorkspaceMemoryTotal]:
        with self._sessions() as session:
            workspaces = session.execute(
                select(Workspace.id, Workspace.name).where(Workspace.is_active.is_(True))
            ).all()
            if not workspaces:
                return []

            counts = session.execute(
                select(
                    EndUser.workspace_id,
                    func.coalesce(func.sum(EndUser.memory_count), 0),
                    func.count(EndUser.id),
                )
                .where(
                    EndUser.workspace_id.in_([wid for wid, _ in workspaces]),
                    EndUser.is_active.is_(True),
                )
                .group_by(EndUser.workspace_id)
            )
            stats = {wid: (int(total), int(users)) for wid, total, users in counts}

        return [
            WorkspaceMemoryTotal(wid, name, *stats.get(wid, (0, 0))) for wid, name in workspaces
        ]

    def append(self, workspace_id: UUID, total_num: int) -> tuple[UUID, datetime]:
        increment_id = uuid4()
        created_at = utc_now_naive()
        with self._sessions.begin() as session:
            session.add(
                MemoryIncrement(
                    id=increment_id,
                    workspace_id=workspace_id,
                    total_num=total_num,
                    created_at=created_at,
                    updated_at=utc_now_naive(),
                )
            )
        return increment_id, created_at
