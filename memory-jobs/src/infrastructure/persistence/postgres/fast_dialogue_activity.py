"""Project a fast Dialogue into the PG activity table.

The API's ``MemoryDisplayRecordService.save_fast_dialogue`` first re-reads the
Neo4j authority (the node must exist, be ``write_mode="fast"`` and have content)
and then appends one activity row. Failures never fail the write: the Neo4j
result is already durable, so a missing projection only delays the activity view.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.dialects.postgresql import insert as pg_insert

from src.models import MemoryDisplayRecord

logger = logging.getLogger(__name__)

SNAPSHOT_CYPHER = (
    "MATCH (d:Dialogue {id: $id, end_user_id: $end_user_id}) "
    "RETURN d.write_mode AS write_mode, d.content AS content, d.created_at AS created_at"
)

#: Same retry budget as the API's ``save_fast_dialogue``.
MAX_ATTEMPTS = 2


def _insert_statement(row: Mapping[str, Any]):
    """Idempotent insert: the API uses the same ``ON CONFLICT DO NOTHING``.

    ``operation_id`` is generated once per ``project()`` call (the retry series),
    so a retry after an uncertain commit collides with the unique
    ``(end_user_id, operation_id, operation, memory_id)`` key instead of
    appending a second row. A replay of the whole task appends a new row, which
    is the API's behavior too.
    """

    return (
        pg_insert(MemoryDisplayRecord)
        .values(**row)
        .on_conflict_do_nothing(
            index_elements=["end_user_id", "operation_id", "operation", "memory_id"]
        )
    )


class PostgresFastDialogueActivityProjector:
    """Re-read the Dialogue snapshot and append the activity row."""

    def __init__(
        self,
        *,
        neo4j_provider: Callable[[], Any],
        session_factory: Callable[[], Any],
    ) -> None:
        self._neo4j_provider = neo4j_provider
        self._session_factory = session_factory

    def project(
        self, *, end_user_id: str, dialogue_id: str, workspace_id: str | None
    ) -> bool:
        snapshot = self._snapshot(end_user_id=end_user_id, dialogue_id=dialogue_id)
        if snapshot is None:
            return False
        content = str(snapshot.get("content") or "")
        if not content.strip():
            return False
        occurred_at = self._as_datetime(snapshot.get("created_at"))
        if occurred_at is None:
            # API parity: ``save_fast_dialogue`` rejects a snapshot whose
            # occurred_at is missing/unparseable instead of substituting the
            # worker clock, which would put the activity row at the wrong time.
            logger.warning(
                "fast dialogue activity skipped: invalid created_at "
                "dialogue_id=%s raw=%r",
                dialogue_id,
                snapshot.get("created_at"),
            )
            return False
        end_user_uuid = self._as_uuid(end_user_id)
        if end_user_uuid is None:
            return False
        workspace_uuid = self._as_uuid(workspace_id)
        if workspace_id and workspace_uuid is None:
            # API parity: ``save_fast_dialogue`` rejects an invalid workspace
            # instead of writing an activity row with a NULL workspace.
            logger.warning(
                "fast dialogue activity skipped: invalid workspace_id=%r "
                "dialogue_id=%s",
                workspace_id,
                dialogue_id,
            )
            return False
        row = {
            "id": uuid.uuid4(),
            "end_user_id": end_user_uuid,
            "workspace_id": workspace_uuid,
            "operation_id": uuid.uuid4(),
            "operation": "WRITE",
            "memory_id": dialogue_id,
            "memory_type": "dialogue",
            "name": "用户对话原文",
            "content": content,
            "occurred_at": occurred_at,
        }
        for attempt in range(MAX_ATTEMPTS):
            try:
                with self._session_factory() as session:
                    with session.begin():
                        session.execute(_insert_statement(row))
                logger.info(
                    "fast dialogue activity projected dialogue_id=%s", dialogue_id
                )
                return True
            except Exception as exc:  # noqa: BLE001 - Neo4j result is already durable
                logger.warning(
                    "fast dialogue activity projection failed (attempt %s/%s): %s",
                    attempt + 1,
                    MAX_ATTEMPTS,
                    exc,
                )
        return False

    def _snapshot(
        self, *, end_user_id: str, dialogue_id: str
    ) -> Mapping[str, Any] | None:
        try:
            with self._neo4j_provider().session() as session:
                record = session.run(
                    SNAPSHOT_CYPHER, id=dialogue_id, end_user_id=end_user_id
                ).single()
        except Exception as exc:  # noqa: BLE001 - projection is best-effort
            logger.warning("fast dialogue snapshot failed: %s", exc)
            return None
        if record is None:
            return None
        data = dict(record)
        if data.get("write_mode") != "fast":
            return None
        return data

    @staticmethod
    def _as_uuid(value: str | None) -> uuid.UUID | None:
        if not value:
            return None
        try:
            return uuid.UUID(str(value))
        except (TypeError, ValueError):
            return None

    @staticmethod
    def _as_datetime(value: Any) -> datetime | None:
        if hasattr(value, "to_native"):
            # Neo4j returns ``neo4j.time.DateTime``; the API converts it too.
            parsed = value.to_native()
        elif isinstance(value, datetime):
            parsed = value
        elif isinstance(value, str):
            try:
                parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            except ValueError:
                return None
        else:
            return None
        # API parity: normalize to naive UTC instead of dropping the offset.
        if parsed.tzinfo is not None:
            parsed = parsed.astimezone(UTC).replace(tzinfo=None)
        return parsed


__all__ = [
    "PostgresFastDialogueActivityProjector",
    "SNAPSHOT_CYPHER",
]
