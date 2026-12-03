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
from datetime import datetime
from typing import Any

import sqlalchemy as sa

logger = logging.getLogger(__name__)

SNAPSHOT_CYPHER = (
    "MATCH (d:Dialogue {id: $id}) "
    "RETURN d.write_mode AS write_mode, d.content AS content, d.created_at AS created_at"
)

DISPLAY_RECORDS = sa.table(
    "memory_display_records",
    sa.column("id", sa.Uuid),
    sa.column("end_user_id", sa.Uuid),
    sa.column("workspace_id", sa.Uuid),
    sa.column("operation_id", sa.Uuid),
    sa.column("operation", sa.String),
    sa.column("memory_id", sa.String),
    sa.column("memory_type", sa.String),
    sa.column("name", sa.String),
    sa.column("content", sa.Text),
    sa.column("occurred_at", sa.DateTime),
)

MAX_ATTEMPTS = 3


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
        occurred_at = self._as_datetime(snapshot.get("created_at")) or datetime.utcnow()
        row = {
            "id": uuid.uuid4(),
            "end_user_id": self._as_uuid(end_user_id),
            "workspace_id": self._as_uuid(workspace_id),
            "operation_id": uuid.uuid4(),
            "operation": "WRITE",
            "memory_id": dialogue_id,
            "memory_type": "dialogue",
            "name": "用户对话原文",
            "content": content,
            "occurred_at": occurred_at,
        }
        if row["end_user_id"] is None:
            return False
        for attempt in range(MAX_ATTEMPTS):
            try:
                with self._session_factory() as session:
                    with session.begin():
                        session.execute(sa.insert(DISPLAY_RECORDS).values(**row))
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
                record = session.run(SNAPSHOT_CYPHER, id=dialogue_id).single()
        except Exception as exc:  # noqa: BLE001 - projection is best-effort
            logger.warning("fast dialogue snapshot failed: %s", exc)
            return None
        if record is None:
            return None
        data = dict(record)
        if data.get("write_mode") != "fast":
            return None
        self._assert_owner(dialogue_id, end_user_id)
        return data

    @staticmethod
    def _assert_owner(dialogue_id: str, end_user_id: str) -> None:
        suffix = dialogue_id.split("_")[1:2]
        if suffix and suffix[0] not in (end_user_id, ""):
            # Dialogue ids embed the owner for the service_api path; a mismatch is
            # suspicious but not fatal (agent ids carry a conversation id instead).
            logger.debug("activity projection owner mismatch id=%s", dialogue_id)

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
        if isinstance(value, datetime):
            return value.replace(tzinfo=None)
        if isinstance(value, str):
            try:
                return datetime.fromisoformat(
                    value.replace("Z", "+00:00")
                ).replace(tzinfo=None)
            except ValueError:
                return None
        return None


__all__ = [
    "DISPLAY_RECORDS",
    "PostgresFastDialogueActivityProjector",
    "SNAPSHOT_CYPHER",
]