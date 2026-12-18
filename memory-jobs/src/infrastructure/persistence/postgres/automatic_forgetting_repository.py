"""Resolve live quota-forgetting scope, then persist count, audit and display."""

from uuid import NAMESPACE_URL, UUID, uuid4, uuid5

from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from src.application.ports.automatic_forgetting import (
    AutomaticForgettingRepository,
    AutomaticForgettingScope,
    PendingDeletion,
)
from src.domain.shared.clock import as_utc_aware, utc_now_naive
from src.infrastructure.persistence.postgres.memory_config_reader import (
    effective_workspace_model_slots,
)
from src.infrastructure.persistence.postgres.scene_community_config import resolve_scene_model
from src.models import EndUser, MemoryConfigRow, Workspace
from src.models.forgetting_model import ForgetAudit
from src.models.memory_engine_display_event_model import MemoryEngineDisplayEvent


class PostgresAutomaticForgetting(AutomaticForgettingRepository):
    def __init__(self, sessions: sessionmaker[Session]) -> None:
        self._sessions = sessions

    def scope(self, user_id: UUID) -> AutomaticForgettingScope | None:
        query = (
            select(
                Workspace,
                MemoryConfigRow.config_id,
                MemoryConfigRow.lambda_mem,
            )
            .join(EndUser, EndUser.workspace_id == Workspace.id)
            .outerjoin(
                MemoryConfigRow,
                (MemoryConfigRow.config_id == Workspace.memory_config)
                & (MemoryConfigRow.workspace_id == Workspace.id),
            )
            .where(
                EndUser.id == user_id,
                EndUser.is_active.is_(True),
                Workspace.is_active.is_(True),
                Workspace.tenant_id.is_not(None),
                (Workspace.storage_type == "neo4j") | Workspace.storage_type.is_(None),
            )
        )
        with self._sessions() as session:
            row = session.execute(query).one_or_none()
            if row is None:
                return None
            workspace, config_id, release_fraction = row
            if config_id is None:
                raise ValueError("No active configuration for automatic forgetting")
            models = effective_workspace_model_slots(session, workspace)
            for slot in ("embedding", "llm"):
                resolve_scene_model(
                    session, getattr(models, slot), slot, workspace.tenant_id, required=True
                )
            fraction = release_fraction if release_fraction is not None else 0.5
            return AutomaticForgettingScope(user_id, workspace.id, workspace.tenant_id, fraction)

    def audit(self, user_id: UUID, deleted: list[PendingDeletion]) -> None:
        if not deleted:
            return
        with self._sessions.begin() as session:
            if session.scalar(select(EndUser.id).where(EndUser.id == user_id)) is None:
                return
            rows = session.scalars(
                select(ForgetAudit)
                .where(
                    ForgetAudit.end_user_id == user_id,
                    ForgetAudit.node_id.in_([event.element_id for event in deleted]),
                )
                .order_by(ForgetAudit.delete_at)
                .with_for_update()
            )
            existing = {row.node_id: row for row in rows}
            for event in deleted:
                current = existing.get(event.element_id)
                timestamp = as_utc_aware(event.deleted_at)
                assert timestamp is not None
                when = timestamp.replace(tzinfo=None)
                if current is not None and current.delete_at >= when:
                    continue
                fields = {
                    "node_type": event.label,
                    "reason": "timeout",
                    "recoverable": True,
                    "operator": None,
                    "delete_at": when,
                    "trigger": 2,
                    "content": event.content,
                    "is_recovered": False,
                }
                if current is None:
                    session.add(
                        ForgetAudit(
                            id=uuid4(), end_user_id=user_id, node_id=event.element_id, **fields
                        )
                    )
                else:
                    for name, value in fields.items():
                        setattr(current, name, value)

    def update_memory_count(self, scope: AutomaticForgettingScope, count: int) -> None:
        with self._sessions.begin() as session:
            session.execute(
                update(EndUser)
                .where(
                    EndUser.id == scope.end_user_id,
                    EndUser.workspace_id == scope.workspace_id,
                    EndUser.is_active.is_(True),
                )
                .values(memory_count=count)
            )

    def record_display_event(
        self, user_id: UUID, operation_id: str, scanned: int, node_counts: dict[str, int]
    ) -> None:
        released = sum(node_counts.values())
        if not released:
            return
        with self._sessions.begin() as session:
            workspace_id = session.scalar(select(EndUser.workspace_id).where(EndUser.id == user_id))
            session.execute(
                insert(MemoryEngineDisplayEvent)
                .values(
                    id=uuid4(),
                    end_user_id=user_id,
                    workspace_id=workspace_id,
                    operation_id=uuid5(NAMESPACE_URL, f"automatic-forgetting:{operation_id}"),
                    engine_type="FORGETTING",
                    details={
                        "scanned_count": scanned,
                        "released_count": released,
                        "node_type_counts": node_counts,
                    },
                    occurred_at=utc_now_naive(),
                )
                .on_conflict_do_nothing(constraint="uq_engine_display_user_type_op")
            )
