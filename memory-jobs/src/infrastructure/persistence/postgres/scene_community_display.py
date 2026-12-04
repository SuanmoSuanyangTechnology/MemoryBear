"""Best-effort SceneCommunity display events with the original deduplication key."""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from typing import Any
from uuid import NAMESPACE_DNS, UUID, uuid4, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from src.application.ports.scene_community import SceneCommunityDisplay
from src.infrastructure.postgres import PostgresManager
from src.models import EndUser
from src.models.memory_engine_display_event_model import MemoryEngineDisplayEvent

logger = logging.getLogger(__name__)

_ENGINE_EVENT_NAMESPACE = uuid5(NAMESPACE_DNS, "memory-bear.engine-display.events")


def _as_count(value: Any) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


class SqlAlchemySceneCommunityDisplay(SceneCommunityDisplay):
    def __init__(self, postgres: PostgresManager) -> None:
        self._postgres = postgres

    def save(self, end_user_id: str, result: dict[str, Any]) -> None:
        if result.get("status") != "success":
            return
        processed = _as_count(result.get("processed_scene_count"))
        new_count = _as_count(result.get("new_community_count"))
        updated_count = _as_count(result.get("existing_community_update_count"))
        fingerprint = result.get("batch_fingerprint")
        if processed <= 0 or (new_count <= 0 and updated_count <= 0) or not fingerprint:
            return
        with self._postgres.session() as session:
            user_id = UUID(end_user_id)
            workspace_id = session.scalar(select(EndUser.workspace_id).where(EndUser.id == user_id))
            session.execute(
                insert(MemoryEngineDisplayEvent)
                .values(
                    id=uuid4(),
                    end_user_id=user_id,
                    workspace_id=workspace_id,
                    operation_id=uuid5(
                        _ENGINE_EVENT_NAMESPACE, f"scene-reconstruction:{fingerprint}"
                    ),
                    engine_type="SCENE_RECONSTRUCTION",
                    details={
                        "processed_scene_count": processed,
                        "new_community_count": new_count,
                        "existing_community_update_count": updated_count,
                        "boundary_established_count": _as_count(
                            result.get("boundary_established_count")
                        ),
                        "summary_refreshed_count": _as_count(result.get("summary_refreshed_count")),
                    },
                    occurred_at=datetime.now(UTC).replace(tzinfo=None),
                )
                .on_conflict_do_nothing(constraint="uq_engine_display_user_type_op")
            )
