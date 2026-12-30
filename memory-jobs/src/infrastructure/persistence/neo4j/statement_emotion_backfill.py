"""Hand-shake backfill of Statement emotions (Neo4j + outbox)."""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import Any

from src.application.ports.outbox.outbox_write import OutboxEnqueueError
from src.domain.write_emotion import (
    build_inherited_emotion,
    build_statement_emotion_fields,
)

logger = logging.getLogger(__name__)

CANDIDATES_CYPHER = """
    MATCH (c:Chunk {dialog_id: $dialogue_id})-[:CONTAINS]->(s:Statement)
    WHERE c.end_user_id = $end_user_id AND c.delete_at IS NULL
      AND s.end_user_id = $end_user_id AND s.delete_at IS NULL
      AND s.speaker = 'user' AND s.emotion_type IS NULL
    RETURN DISTINCT s.id AS id, s.statement AS statement
"""

SAVE_CYPHER = """
    UNWIND $rows AS row
    MATCH (s:Statement {id: row.id})
    WHERE s.end_user_id = $end_user_id AND s.speaker = 'user'
    SET s._emotion_backfill_lock = true
    REMOVE s._emotion_backfill_lock
    WITH s, row
    WHERE s.delete_at IS NULL AND s.emotion_type IS NULL
    SET s.emotion_type = row.emotion_type,
        s.emotion_intensity = row.emotion_intensity,
        s.emotion_keywords = row.emotion_keywords,
        s.emotion_subject = row.emotion_subject,
        s.emotion_target = row.emotion_target
    RETURN s.id AS id
"""


def _backfill_in_transaction(
    tx: Any,
    *,
    end_user_id: str,
    dialogue_id: str,
    inherited: Any,
) -> list[str]:
    """Read candidates and write backfills in one managed write transaction.

    The API does the same in ``execute_write_transaction``: the candidate set
    cannot change between the read and the write, and the driver can retry the
    whole callback on a transient conflict.
    """

    candidates = tx.run(
        CANDIDATES_CYPHER,
        dialogue_id=dialogue_id,
        end_user_id=end_user_id,
    ).data()
    rows = [
        {
            "id": row["id"],
            **build_statement_emotion_fields(row.get("statement"), inherited),
        }
        for row in candidates
        if row.get("id")
    ]
    if not rows:
        return []
    saved = tx.run(SAVE_CYPHER, rows=rows, end_user_id=end_user_id).data()
    return list(dict.fromkeys(str(row["id"]) for row in saved if row.get("id")))


class Neo4jStatementEmotionBackfill:
    """Only fills empty Statement emotions; never overwrites an existing value."""

    def __init__(
        self,
        client_provider: Callable[[], Any],
        *,
        emit_upsert: Callable[[Sequence[str]], None] | None = None,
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
    ) -> int:
        inherited = build_inherited_emotion(emotion, emotion_score)
        if inherited is None or not end_user_id or not dialogue_id:
            return 0
        updated: list[str] = []
        try:
            with self._client_provider().session() as session:
                updated = session.execute_write(
                    lambda tx: _backfill_in_transaction(
                        tx,
                        end_user_id=end_user_id,
                        dialogue_id=dialogue_id,
                        inherited=inherited,
                    )
                )
        except Exception as exc:  # noqa: BLE001 - parity: log and keep the fast result
            logger.warning(
                "statement emotion backfill failed: dialogue_id=%s end_user_id=%s error=%s",
                dialogue_id,
                end_user_id,
                type(exc).__name__,
            )
            return 0
        if updated and self._emit_upsert is not None:
            try:
                self._emit_upsert(updated)
            except Exception as exc:  # noqa: BLE001 - ES catches up on the next upsert
                logger.warning(
                    "statement emotion backfill outbox failed: dialogue_id=%s end_user_id=%s "
                    "neo4j_updated=%d outbox=failed error=%s",
                    dialogue_id,
                    end_user_id,
                    len(updated),
                    exc.reason if isinstance(exc, OutboxEnqueueError) else type(exc).__name__,
                )
                # API parity: a failed outbox enqueue reports 0 to the caller.
                return 0
        return len(updated)


__all__ = ["CANDIDATES_CYPHER", "SAVE_CYPHER", "Neo4jStatementEmotionBackfill"]
