"""Read and update the host-owned implicit-emotions cache in short sessions."""

from datetime import datetime, timedelta
from uuid import UUID, uuid4

from sqlalchemy import String, cast, exists, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from src.application.ports.implicit_emotions import ImplicitEmotionsRepository
from src.application.ports.task_context import TaskScope
from src.domain.shared.clock import utc_now_naive
from src.infrastructure.persistence.postgres.task_context_repository import (
    SqlAlchemyTaskContextRepository,
)
from src.models import EndUser, Workspace
from src.models.emotion_model import EmotionStorage


class PostgresImplicitEmotions(ImplicitEmotionsRepository):
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    def stored_page(self, after_id: str | None, limit: int) -> list[tuple[str, datetime | None]]:
        query = (
            select(EmotionStorage.end_user_id, EmotionStorage.updated_at)
            .join(EndUser, cast(EndUser.id, String) == EmotionStorage.end_user_id)
            .join(Workspace, EndUser.workspace_id == Workspace.id)
            .where(
                EndUser.is_active.is_(True),
                EndUser.memory_count > 0,
                Workspace.storage_type.is_distinct_from("rag"),
            )
            .order_by(EmotionStorage.end_user_id)
            .limit(limit)
        )
        if after_id is not None:
            query = query.where(EmotionStorage.end_user_id > after_id)
        with self._sessions() as session:
            return [(user_id, updated_at) for user_id, updated_at in session.execute(query)]

    def new_page(self, after_id: UUID | None, limit: int, today: datetime) -> list[UUID]:
        query = (
            select(EndUser.id)
            .join(Workspace, EndUser.workspace_id == Workspace.id)
            .where(
                EndUser.is_active.is_(True),
                EndUser.memory_count > 0,
                EndUser.created_at >= today,
                EndUser.created_at < today + timedelta(days=1),
                ~exists().where(EmotionStorage.end_user_id == cast(EndUser.id, String)),
                Workspace.storage_type.is_distinct_from("rag"),
            )
            .order_by(EndUser.id)
            .limit(limit)
        )
        if after_id is not None:
            query = query.where(EndUser.id > after_id)
        with self._sessions() as session:
            return list(session.scalars(query))

    def scope(self, user: UUID, workspace: UUID | None) -> TaskScope | None:
        query = (
            select(Workspace.id, Workspace.tenant_id)
            .join(EndUser, EndUser.workspace_id == Workspace.id)
            .where(
                EndUser.id == user,
                EndUser.is_active.is_(True),
                Workspace.is_active.is_(True),
                Workspace.tenant_id.is_not(None),
                Workspace.storage_type.is_distinct_from("rag"),
            )
        )
        if workspace is not None:
            query = query.where(Workspace.id == workspace)
        with self._sessions() as session:
            row = session.execute(query).one_or_none()
        return TaskScope(row.id, row.tenant_id, user, actor_id=None) if row else None

    def exists(self, user_id: str) -> bool:
        with self._sessions() as session:
            return bool(
                session.scalar(select(exists().where(EmotionStorage.end_user_id == user_id)))
            )

    def save_profile(self, context: dict, data: dict[str, object]) -> None:
        now = utc_now_naive()
        with self._sessions.begin() as session:
            SqlAlchemyTaskContextRepository.guard(session, context)
            fields = {"implicit_profile": data, "implicit_generated_at": now, "updated_at": now}
            statement = insert(EmotionStorage).values(
                id=uuid4(), end_user_id=context["end_user_id"], created_at=now, **fields
            )
            session.execute(
                statement.on_conflict_do_update(
                    index_elements=[EmotionStorage.end_user_id],
                    set_=fields,
                )
            )
