"""Best-effort summary display using the original source-version deduplication key."""

import hashlib
from datetime import UTC, datetime
from uuid import NAMESPACE_DNS, UUID, uuid4, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from src.application.ports.scene_summary import SceneSummaryDisplay
from src.infrastructure.postgres import PostgresManager
from src.models import EndUser
from src.models.memory_engine_display_event_model import MemoryEngineDisplayEvent

_NAMESPACE = uuid5(NAMESPACE_DNS, "memory-bear.engine-display.events")


class PostgresSceneSummaryDisplay(SceneSummaryDisplay):
    def __init__(self, postgres: PostgresManager):
        self._postgres = postgres

    def save(self, end_user_id, summary):
        summary_id = summary.get("id")
        turn_count = max(int(summary.get("turn_count") or 0), 0)
        if not summary_id or turn_count <= 0:
            return
        source_ids = summary.get("source_message_ids") or []
        version = hashlib.sha256(
            "|".join(str(item) for item in source_ids).encode("utf-8")
        ).hexdigest()
        with self._postgres.session() as session:
            user_id = UUID(end_user_id)
            workspace_id = session.scalar(select(EndUser.workspace_id).where(EndUser.id == user_id))
            session.execute(
                insert(MemoryEngineDisplayEvent)
                .values(
                    id=uuid4(),
                    end_user_id=user_id,
                    workspace_id=workspace_id,
                    operation_id=uuid5(_NAMESPACE, f"scene-summary:{summary_id}:{version}"),
                    engine_type="SCENE_SUMMARY",
                    details=dict(
                        scene_summary_id=str(summary_id),
                        source_version=version,
                        turn_count=turn_count,
                        source_message_count=len(source_ids),
                    ),
                    occurred_at=datetime.now(UTC).replace(tzinfo=None),
                )
                .on_conflict_do_nothing(constraint="uq_engine_display_user_type_op")
            )
