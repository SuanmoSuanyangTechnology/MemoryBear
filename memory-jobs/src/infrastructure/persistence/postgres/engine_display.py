"""Persist normal-write engine display events into ``memory_engine_display_records``."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Sequence

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from src.application.ports.write.display import EngineDisplayEvent, EngineDisplayWriter
from src.domain.shared.clock import utc_now_naive
from src.models import EndUser
from src.models.memory_engine_display_event_model import MemoryEngineDisplayEvent

logger = logging.getLogger(__name__)


class PostgresEngineDisplayWriter(EngineDisplayWriter):
    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory

    def save_events(
        self,
        *,
        end_user_id: str,
        events: Sequence[EngineDisplayEvent],
    ) -> None:
        if not events:
            return
        try:
            user_uuid = uuid.UUID(str(end_user_id))
        except (ValueError, AttributeError, TypeError):
            logger.warning(
                "[EngineDisplay] 无法将 end_user_id 转为 UUID: %s", end_user_id
            )
            return

        shared_operation_id = uuid.uuid4()
        occurred_at = utc_now_naive()
        rows = [
            {
                "id": uuid.uuid4(),
                "end_user_id": user_uuid,
                "operation_id": event.operation_id or shared_operation_id,
                "engine_type": event.engine_type,
                "details": dict(event.details),
                "occurred_at": occurred_at,
            }
            for event in events
        ]
        try:
            with self._session_factory() as session:
                with session.begin():
                    workspace_uuid = session.scalar(
                        select(EndUser.workspace_id).where(EndUser.id == user_uuid)
                    )
                    values = [
                        {**row, "workspace_id": workspace_uuid} for row in rows
                    ]
                    session.execute(
                        pg_insert(MemoryEngineDisplayEvent)
                        .values(values)
                        .on_conflict_do_nothing(
                            constraint="uq_engine_display_user_type_op"
                        )
                    )
        except Exception as exc:  # noqa: BLE001 - display is best effort
            logger.error(
                "[EngineDisplay] PG 写入失败: end_user_id=%s, error=%s",
                end_user_id,
                exc,
                exc_info=True,
            )
            return
        logger.info(
            "[EngineDisplay] PG 写入成功: end_user_id=%s, operation_ids=%s, engines=%s",
            end_user_id,
            [str(row["operation_id"]) for row in rows],
            [event.engine_type for event in events],
        )


__all__ = ["PostgresEngineDisplayWriter"]