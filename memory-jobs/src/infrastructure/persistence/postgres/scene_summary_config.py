"""Read the payload's config ID on every generation; no Redis configuration cache."""

from uuid import UUID

from sqlalchemy import select

from src.application.ports.scene_summary import SceneSummaryConfig, SceneSummaryConfiguration
from src.infrastructure.persistence.postgres.scene_community_config import (
    load_scene_config_snapshot,
)
from src.infrastructure.postgres import PostgresManager
from src.models import EndUser


class PostgresSceneSummaryConfiguration(SceneSummaryConfiguration):
    def __init__(self, postgres: PostgresManager):
        self._postgres = postgres

    def is_active(self, end_user_id: str) -> bool:
        with self._postgres.session() as session:
            return (
                session.scalar(
                    select(EndUser.id).where(
                        EndUser.id == UUID(end_user_id), EndUser.is_active.is_(True)
                    )
                )
                is not None
            )

    def load(self, config_id: str) -> SceneSummaryConfig:
        with self._postgres.session() as session:
            snapshot = load_scene_config_snapshot(session, UUID(config_id))
            return SceneSummaryConfig(
                config_id=snapshot.config_id,
                tenant_id=snapshot.tenant_id,
                llm_model_id=snapshot.llm_model_id,
                embedding_model_id=snapshot.embedding_model_id,
                scene_idle_timeout_seconds=snapshot.scene_idle_timeout_seconds,
                scene_min_chars_to_summary=snapshot.scene_min_chars_to_summary,
                batch_trigger_count=snapshot.batch_trigger_count,
            )
