"""Best-effort PREFERENCE display event writer (API parity).

Mirrors ``MemoryEngineDisplayService.save_preference_event`` +
``_persist_events``: one row in ``memory_engine_display_records`` keyed by the
stable ``(end_user_id, engine_type, operation_id)`` unique constraint; a failed
write only logs.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Mapping
from datetime import datetime
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from src.application.ports.write.preference import PreferenceDisplayWriter
from src.models import EndUser
from src.models.memory_engine_display_event_model import MemoryEngineDisplayEvent

logger = logging.getLogger(__name__)


class PostgresPreferenceDisplayWriter(PreferenceDisplayWriter):
    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory

    def write(
        self,
        *,
        end_user_id: str,
        operation_id: UUID,
        details: Mapping[str, int],
        occurred_at: datetime,
    ) -> None:
        try:
            user_uuid = uuid.UUID(end_user_id)
        except (ValueError, AttributeError, TypeError):
            logger.warning(
                "[EngineDisplay] 无法将 end_user_id 转为 UUID: %s", end_user_id
            )
            return

        try:
            with self._session_factory() as session:
                workspace_uuid = session.scalar(
                    select(EndUser.workspace_id).where(EndUser.id == user_uuid)
                )
                session.execute(
                    pg_insert(MemoryEngineDisplayEvent)
                    .values(
                        id=uuid.uuid4(),
                        end_user_id=user_uuid,
                        workspace_id=workspace_uuid,
                        operation_id=operation_id,
                        engine_type="PREFERENCE",
                        details=dict(details),
                        occurred_at=occurred_at,
                    )
                    .on_conflict_do_nothing(
                        constraint="uq_engine_display_user_type_op"
                    )
                )
                session.commit()
        except Exception as exc:  # noqa: BLE001 - best effort display write
            logger.error(
                "[EngineDisplay] PG 写入失败: end_user_id=%s, error=%s",
                end_user_id,
                exc,
                exc_info=True,
            )
            return
        logger.info(
            "[EngineDisplay] PG 写入成功: end_user_id=%s, "
            "operation_ids=%s, engines=%s",
            end_user_id,
            [str(operation_id)],
            ["PREFERENCE"],
        )


__all__ = ["PostgresPreferenceDisplayWriter"]