"""Read the switch and validate the currently selected workspace models."""

from uuid import UUID

from sqlalchemy import select

from src.application.ports.ai_personality import PersonalityModel
from src.infrastructure.persistence.postgres.scene_community_config import (
    resolve_workspace_snapshot,
)
from src.infrastructure.postgres import PostgresManager
from src.models import MemoryConfigRow, Workspace


class PostgresPersonalityConfig:
    def __init__(self, postgres: PostgresManager) -> None:
        self._postgres = postgres

    def load(self, workspace: str) -> PersonalityModel | None:
        with self._postgres.session() as session:
            row = session.execute(
                select(Workspace, MemoryConfigRow, MemoryConfigRow.personality_anchor_enabled)
                .join(MemoryConfigRow, MemoryConfigRow.config_id == Workspace.memory_config)
                .where(
                    Workspace.id == UUID(workspace),
                    Workspace.is_active.is_(True),
                    MemoryConfigRow.workspace_id == Workspace.id,
                )
            ).one_or_none()
            if row is None or row.personality_anchor_enabled is None:
                raise ValueError(f"Missing active configuration for workspace {workspace}")
            if not row.personality_anchor_enabled:
                return None
            # Like API MemoryConfigService, use the workspace's frozen model slots.
            # The global default preset is only a template at workspace creation.
            owner, config, _ = row
            try:
                snapshot = resolve_workspace_snapshot(session, config, owner)
            except TypeError as exc:
                raise ValueError(f"Invalid workspace configuration {config.config_id}") from exc
            return PersonalityModel(snapshot.llm_model_id, snapshot.tenant_id)
