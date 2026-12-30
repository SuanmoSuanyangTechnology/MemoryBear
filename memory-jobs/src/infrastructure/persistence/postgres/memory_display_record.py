"""Replace a fast Dialogue activity row with summary rows (API parity).

Ports ``MemoryDisplayRecordService.replace_dialogue_with_summaries``: one
transaction deletes all Fast Dialogue ``WRITE`` rows for the dialogue and
inserts one ``WRITE`` row per valid summary (idempotent on the unique
constraint), with two attempts and best-effort failure semantics.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Sequence
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import delete
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.orm import Session

from src.application.ports.write.display import DialogueSummaryDisplay
from src.domain.shared.clock import utc_now_naive
from src.models import MemoryDisplayRecord

logger = logging.getLogger(__name__)

#: Same retry budget as the API service.
MAX_RETRIES = 2


def _as_uuid(value: Any) -> uuid.UUID | None:
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    return uuid.UUID(str(value))


def _as_naive_utc(value: Any) -> datetime | None:
    if value is None:
        return None
    if hasattr(value, "to_native"):
        value = value.to_native()
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is not None:
        return value.astimezone(UTC).replace(tzinfo=None)
    return value


class PostgresDialogueSummaryDisplay(DialogueSummaryDisplay):
    def __init__(self, session_factory: Callable[[], Session]) -> None:
        self._session_factory = session_factory

    def replace_dialogue_with_summaries(
        self,
        *,
        summaries: Sequence[Any],
        end_user_id: str,
        workspace_id: str | None,
    ) -> bool:
        if not summaries:
            return False
        try:
            end_user_uuid = _as_uuid(end_user_id)
            workspace_uuid = _as_uuid(workspace_id)
        except (ValueError, AttributeError, TypeError):
            logger.warning(
                "[MemoryDisplayRecord] 无法将 end_user_id 转为 UUID: %s",
                end_user_id,
            )
            return False

        valid_summaries = [
            summary
            for summary in summaries
            if getattr(summary, "memory_type", None)
            and str(summary.memory_type).strip()
        ]
        if not valid_summaries:
            logger.debug(
                "[MemoryDisplayRecord] 所有 Summary 的 memory_type 为空，跳过 PG 写入"
            )
            return False

        dialog_ids = {
            str(getattr(summary, "dialog_id", "") or "").strip()
            for summary in valid_summaries
        }
        if len(dialog_ids) != 1:
            logger.error(
                "[MemoryDisplayRecord] Summary 批次 dialog_id 不一致，保留 Dialogue: %s",
                sorted(dialog_ids),
            )
            return False
        dialogue_id = next(iter(dialog_ids))
        if not dialogue_id:
            logger.error("[MemoryDisplayRecord] Summary dialog_id 为空，保留 Dialogue")
            return False

        if any(
            str(getattr(summary, "end_user_id", "")) != str(end_user_id)
            for summary in valid_summaries
        ):
            logger.error(
                "[MemoryDisplayRecord] Summary 批次包含其它用户，保留 Dialogue: "
                "end_user_id=%s, dialogue_id=%s",
                end_user_id,
                dialogue_id,
            )
            return False

        dedup_map: dict[Any, Any] = {}
        for summary in valid_summaries:
            dedup_map.setdefault(summary.id, summary)
        deduped = list(dedup_map.values())

        operation_id = uuid.uuid4()
        last_error: Exception | None = None
        for attempt in range(MAX_RETRIES):
            try:
                with self._session_factory() as session:
                    with session.begin():
                        session.execute(
                            delete(MemoryDisplayRecord).where(
                                MemoryDisplayRecord.end_user_id == end_user_uuid,
                                MemoryDisplayRecord.operation == "WRITE",
                                MemoryDisplayRecord.memory_id == dialogue_id,
                                MemoryDisplayRecord.memory_type == "dialogue",
                            )
                        )
                        occurred_at = (
                            _as_naive_utc(
                                getattr(deduped[0], "created_at", None)
                            )
                            or utc_now_naive()
                        )
                        records = []
                        for summary in deduped:
                            name = (
                                summary.name
                                if summary.name and str(summary.name).strip()
                                else f"记忆_{summary.id[:8]}"
                            )
                            records.append(
                                {
                                    "id": uuid.uuid4(),
                                    "end_user_id": end_user_uuid,
                                    "workspace_id": workspace_uuid,
                                    "operation_id": operation_id,
                                    "operation": "WRITE",
                                    "memory_id": summary.id,
                                    "memory_type": str(summary.memory_type).strip(),
                                    "name": str(name).strip(),
                                    "content": summary.content or "",
                                    "score": None,
                                    "rank": None,
                                    "search_mode": None,
                                    "query": None,
                                    "occurred_at": occurred_at,
                                }
                            )
                        result = session.execute(
                            pg_insert(MemoryDisplayRecord)
                            .values(records)
                            .on_conflict_do_nothing(
                                constraint="uq_memory_display_records_user_op_memory"
                            )
                        )
                        inserted = int(result.rowcount or 0)
                logger.info(
                    "[MemoryDisplayRecord] Dialogue 已替换为 Summary: "
                    "end_user_id=%s, dialogue_id=%s, operation_id=%s, "
                    "count=%s, inserted=%s",
                    end_user_id,
                    dialogue_id,
                    operation_id,
                    len(records),
                    inserted,
                )
                return True
            except Exception as exc:  # noqa: BLE001 - best effort projection
                last_error = exc
                logger.warning(
                    "[MemoryDisplayRecord] PG 写入失败 (attempt %s/%s): %s",
                    attempt + 1,
                    MAX_RETRIES,
                    exc,
                    exc_info=True,
                )

        logger.error(
            "[MemoryDisplayRecord] Dialogue 替换重试耗尽，原活动保持不变: "
            "end_user_id=%s, dialogue_id=%s, operation_id=%s, error=%s",
            end_user_id,
            dialogue_id,
            operation_id,
            last_error,
        )
        return False


__all__ = ["MAX_RETRIES", "PostgresDialogueSummaryDisplay"]