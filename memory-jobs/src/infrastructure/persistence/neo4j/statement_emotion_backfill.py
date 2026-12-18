"""Hand-shake backfill of Statement emotions (Neo4j + outbox)."""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Sequence
from typing import Any

from src.domain.write_emotion import (
    build_inherited_emotion,
    build_statement_emotion_fields,
)

logger = logging.getLogger(__name__)

#: ``(statement id, outbox event id)`` pairs Neo4j committed for projection.
ProjectedStatement = tuple[str, str]

# API parity: a candidate is either still missing its emotion, or it already
# carries a marker from a previous attempt whose outbox publish never landed.
# ``project_only`` resumes those markers without touching Statement emotion.
CANDIDATES_CYPHER = """
    MATCH (c:Chunk {dialog_id: $dialogue_id})-[:CONTAINS]->(s:Statement)
    WHERE c.end_user_id = $end_user_id AND c.delete_at IS NULL
      AND s.end_user_id = $end_user_id AND s.delete_at IS NULL AND s.speaker = 'user'
      AND (s._emotion_backfill_event_id IS NOT NULL
           OR (NOT $project_only AND s.emotion_type IS NULL))
    RETURN DISTINCT s.id AS id, s.statement AS statement
"""

# 拿到 Statement 写锁后再判是否仍待补写。事件 ID 和情绪字段一起提交。
SAVE_CYPHER = """
    UNWIND $rows AS row
    MATCH (s:Statement {id: row.id})
    WHERE s.end_user_id = $end_user_id AND s.speaker = 'user'
    SET s._emotion_backfill_lock = true
    REMOVE s._emotion_backfill_lock
    WITH s, row
    WHERE s.delete_at IS NULL
    FOREACH (_ IN CASE WHEN NOT $project_only AND s.emotion_type IS NULL THEN [1] ELSE [] END |
        SET s.emotion_type = row.emotion_type,
            s.emotion_intensity = row.emotion_intensity,
            s.emotion_keywords = row.emotion_keywords,
            s.emotion_subject = row.emotion_subject,
            s.emotion_target = row.emotion_target,
            s._emotion_backfill_event_id = row.event_id
    )
    WITH s
    WHERE s._emotion_backfill_event_id IS NOT NULL
    RETURN s.id AS id, s._emotion_backfill_event_id AS event_id
"""

PROJECTED_CYPHER = """
    UNWIND $rows AS row
    MATCH (s:Statement {id: row.id})
    WHERE s.end_user_id = $end_user_id AND s._emotion_backfill_event_id = row.event_id
    REMOVE s._emotion_backfill_event_id
"""


def _save_in_transaction(
    tx: Any,
    *,
    end_user_id: str,
    dialogue_id: str,
    inherited: Any,
    project_only: bool,
) -> list[ProjectedStatement]:
    """Read candidates and write the emotion plus its outbox marker.

    The API does the same in one managed write transaction: the candidate set
    cannot change between the read and the write, and the driver can retry the
    whole callback on a transient conflict.
    """

    candidates = tx.run(
        CANDIDATES_CYPHER,
        dialogue_id=dialogue_id,
        end_user_id=end_user_id,
        project_only=project_only,
    ).data()
    rows = [
        {
            "id": row["id"],
            "event_id": str(uuid.uuid4()),
            **(build_statement_emotion_fields(row.get("statement"), inherited)
               if inherited is not None else {}),
        }
        for row in candidates
        if row.get("id")
    ]
    if not rows:
        return []
    saved = tx.run(
        SAVE_CYPHER,
        rows=rows,
        end_user_id=end_user_id,
        project_only=project_only,
    ).data()
    return [
        (str(row["id"]), str(row["event_id"]))
        for row in saved
        if row.get("id") and row.get("event_id")
    ]


class Neo4jStatementEmotionBackfill:
    """Fills empty Statement emotions and resumes unqueued projections.

    Never overwrites an existing emotion: with ``project_only`` it only clears
    the markers of rows whose publish already succeeded.
    """

    def __init__(
        self,
        client_provider: Callable[[], Any],
        *,
        emit_upsert: Callable[[Sequence[ProjectedStatement]], None] | None = None,
    ) -> None:
        self._client_provider = client_provider
        self._emit_upsert = emit_upsert

    def backfill(
        self,
        *,
        end_user_id: str,
        dialogue_id: str,
        emotion: object,
        emotion_score: object,
        project_only: bool = False,
    ) -> int:
        inherited = None if project_only else build_inherited_emotion(emotion, emotion_score)
        if (inherited is None and not project_only) or not end_user_id or not dialogue_id:
            return 0
        try:
            with self._client_provider().session() as session:
                projected = session.execute_write(
                    lambda tx: _save_in_transaction(
                        tx,
                        end_user_id=end_user_id,
                        dialogue_id=dialogue_id,
                        inherited=inherited,
                        project_only=project_only,
                    )
                )
        except Exception as exc:  # noqa: BLE001 - parity: log and keep the fast result
            logger.warning(
                "statement emotion backfill failed: dialogue=%s end_user=%s error=%s",
                dialogue_id,
                end_user_id,
                exc,
            )
            return 0
        if not projected:
            return 0
        if self._emit_upsert is not None:
            try:
                self._emit_upsert(projected)
            except Exception as exc:  # noqa: BLE001 - ES catches up on the next upsert
                # API parity: the marker stays in Neo4j, so the next write attempt
                # resumes the projection instead of losing it.
                logger.warning("emotion backfill outbox failed: %s", exc)
                return 0
        try:
            self._clear_markers(end_user_id=end_user_id, projected=projected)
        except Exception as exc:  # noqa: BLE001 - the projection already landed
            logger.warning("emotion backfill marker cleanup failed: %s", exc)
        return len(projected)

    def _clear_markers(
        self, *, end_user_id: str, projected: Sequence[ProjectedStatement]
    ) -> None:
        rows = [{"id": node_id, "event_id": event_id} for node_id, event_id in projected]
        with self._client_provider().session() as session:
            session.execute_write(
                lambda tx: tx.run(
                    PROJECTED_CYPHER, rows=rows, end_user_id=end_user_id
                ).consume()
            )


__all__ = [
    "CANDIDATES_CYPHER",
    "PROJECTED_CYPHER",
    "ProjectedStatement",
    "SAVE_CYPHER",
    "Neo4jStatementEmotionBackfill",
]
