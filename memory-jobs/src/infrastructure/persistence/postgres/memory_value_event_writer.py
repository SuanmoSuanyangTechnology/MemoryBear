"""Persist the API's MEMORY_VALUE / VALUE_EVALUATED event unchanged."""

from __future__ import annotations

import logging
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any
from uuid import NAMESPACE_DNS, UUID, uuid4, uuid5

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from src.application.ports.gds_topology import MemoryValueEventWriter
from src.models.end_user_model import EndUser
from src.models.memory_engine_display_event_model import MemoryEngineDisplayEvent

logger = logging.getLogger(__name__)
_ENGINE_EVENT_NAMESPACE = uuid5(NAMESPACE_DNS, "memory-bear.engine-display.events")


def _as_count(value: Any) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


class PostgresMemoryValueEventWriter(MemoryValueEventWriter):
    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory

    def save(self, end_user_id: str, result: Mapping[str, Any], task_id: str | None) -> None:
        if not task_id or result.get("status") != "success":
            return
        written = _as_count(result.get("node_properties_written"))
        if written <= 0:
            return
        counts = result.get("affected_counts_by_label")
        statement_count = _as_count(counts.get("Statement")) if isinstance(counts, dict) else 0
        try:
            operation_id = UUID(str(task_id))
        except (ValueError, AttributeError, TypeError):
            operation_id = uuid5(_ENGINE_EVENT_NAMESPACE, f"memory-value:{task_id}")
        try:
            user_id = UUID(end_user_id)
        except (ValueError, AttributeError, TypeError):
            logger.warning("Invalid GDS display user UUID: %s", end_user_id)
            return
        occurred_at = datetime.now(UTC).replace(tzinfo=None)
        with self._session_factory() as session, session.begin():
            workspace_id = session.scalar(select(EndUser.workspace_id).where(EndUser.id == user_id))
            session.execute(
                pg_insert(MemoryEngineDisplayEvent)
                .values(
                    id=uuid4(),
                    end_user_id=user_id,
                    workspace_id=workspace_id,
                    operation_id=operation_id,
                    engine_type="MEMORY_VALUE",
                    details={
                        "activity_type": "VALUE_EVALUATED",
                        "evaluated_node_count": written,
                        "statement_count": statement_count,
                    },
                    occurred_at=occurred_at,
                )
                .on_conflict_do_nothing(constraint="uq_engine_display_user_type_op")
            )
