"""Read-only projections used by the workspace snapshot worker."""

from contextlib import contextmanager
from uuid import UUID

from sqlalchemy import func, select, text

from src.application.ports.workspace_statistics import WorkspacePage
from src.infrastructure.postgres import PostgresManager
from src.models import Conversation, EndUser, EndUserInfo, MemoryMessage, Workspace
from src.models.emotion_model import EmotionStorage
from src.models.forgetting_model import ForgetAudit


class PostgresWorkspaceStatisticsReader:
    def __init__(self, postgres: PostgresManager) -> None:
        self._pg = postgres

    @contextmanager
    def _read_session(self):
        # The legacy worker uses get_db_read with a 60-second statement timeout.
        with self._pg.session_factory()() as db:
            db.execute(text("SET TRANSACTION READ ONLY"))
            db.execute(text("SET LOCAL statement_timeout = '60s'"))
            yield db

    def _ids_page(self, column, predicate, after: UUID | None, limit: int) -> list[UUID]:
        statement = select(column).where(predicate)
        if after is not None:
            statement = statement.where(column > after)
        with self._read_session() as db:
            return list(db.scalars(statement.order_by(column).limit(limit)))

    def workspaces(self, after: UUID | None) -> list[UUID]:
        return self._ids_page(Workspace.id, Workspace.is_active.is_(True), after, 500)

    def users(self, workspace: UUID, after: UUID | None) -> list[UUID]:
        return self._ids_page(
            EndUser.id,
            (EndUser.workspace_id == workspace) & EndUser.is_active.is_(True),
            after,
            1000,
        )

    def read_page(self, users: list[UUID]) -> WorkspacePage:
        strings = [str(uid) for uid in users]
        sources = (
            select(MemoryMessage.end_user_id, MemoryMessage.source)
            .where(
                MemoryMessage.end_user_id.in_(strings),
                MemoryMessage.conversation_id.is_(None),
                MemoryMessage.source.in_(("service_api", "mcp")),
            )
            .distinct()
            .subquery()
        )
        with self._read_session() as db:
            perceptual = db.scalar(
                text(
                    "SELECT count(*) FROM memory_perceptual "
                    "WHERE end_user_id = ANY(CAST(:ids AS uuid[]))"
                ),
                {"ids": users},
            )
            active = db.scalar(
                select(func.count())
                .select_from(Conversation)
                .where(
                    Conversation.user_id.in_(strings),
                    Conversation.is_active.is_(True),
                    Conversation.app_id != UUID("00000000-0000-0000-0000-000000000001"),
                )
            )
            direct = db.scalar(select(func.count()).select_from(sources))
            forgotten = db.scalar(
                select(func.count())
                .select_from(ForgetAudit)
                .where(ForgetAudit.end_user_id.in_(users))
            )
            profiles = db.scalars(
                select(EmotionStorage.implicit_profile).where(
                    EmotionStorage.end_user_id.in_(strings)
                )
            ).all()
            cards = db.execute(
                select(EndUserInfo.meta_data_new, Workspace.tenant_id)
                .join(EndUser, EndUser.id == EndUserInfo.end_user_id)
                .join(Workspace, Workspace.id == EndUser.workspace_id)
                .where(EndUserInfo.end_user_id.in_(users))
            ).all()
        habits = sum(
            len(p["habits"])
            for p in profiles
            if isinstance(p, dict) and isinstance(p.get("habits"), list)
        )
        return WorkspacePage(
            counts={
                "PERCEPTUAL_MEMORY": perceptual,
                "WORKING_MEMORY": active + direct,
                "FORGET_MEMORY": forgotten,
                "IMPLICIT_MEMORY": habits,
            },
            profiles=[(metadata, tenant) for metadata, tenant in cards],
        )
