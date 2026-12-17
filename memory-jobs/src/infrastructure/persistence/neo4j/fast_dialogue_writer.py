"""MERGE one fast-write ``:Dialogue`` node.

The API writes the Dialogue through ``DIALOGUE_NODE_SAVE``, reads the ``prev_*``
columns from that same statement (inside the node write lock) and retries a
deadlock three times; the projection event is enqueued after the commit. This
adapter keeps that shape so the fast/normal hand-shake sees a real "state before
this write" and ES receives every fast-write Dialogue that actually changed.

The statement returns a ``null`` identity when the normal-over-fast guard skipped
every write. In that case nothing is projected: the node is unchanged, and the
API's unconditional ``RETURN n.id`` would publish a false ``UPSERT``.
"""

from __future__ import annotations

import logging
import math
import time
from collections.abc import Callable, Mapping
from typing import Any

from src.infrastructure.persistence.neo4j import dialogue_write_queries as queries
from src.infrastructure.persistence.neo4j.deadlock import (
    DEADLOCK_BACKOFF_SECONDS,
    MAX_COMMIT_ATTEMPTS,
    is_deadlock,
)

logger = logging.getLogger(__name__)

#: Explicit whitelist of the parameters ``DIALOGUE_NODE_SAVE`` reads; keep it in
#: sync with the Cypher. ``workspace_id`` is intentionally absent: the API's
#: Dialogue write does not persist it on the node either.
_DIALOGUE_KEYS = (
    "id",
    "name",
    "content",
    "dialog_embedding",
    "ref_id",
    "end_user_id",
    "run_id",
    "created_at",
    "config_id",
    "write_mode",
    "emotion",
    "emotion_score",
)


def _previous_state(row: Mapping[str, Any]) -> dict[str, Any]:
    """Normalize the pre-write state like the API's ``_dialogue_write_state``."""
    write_mode = row.get("prev_write_mode")
    emotion = row.get("prev_emotion")
    score = row.get("prev_emotion_score")
    if isinstance(score, bool) or not isinstance(score, (int, float)) or math.isnan(score):
        score = None
    return {
        "write_mode": write_mode if isinstance(write_mode, str) else None,
        "emotion": emotion if isinstance(emotion, str) else None,
        "emotion_score": float(score) if score is not None else None,
        "content_written": bool(row.get("wrote_content")),
    }


class Neo4jFastDialogueWriter:
    """Write the single-node graph the fast path produces."""

    def __init__(
        self,
        client_provider: Callable[[], Any],
        *,
        outbox: Callable[[str], None] | None = None,
        sleep: Callable[[float], None] | None = None,
    ) -> None:
        self._client_provider = client_provider
        self._outbox = outbox
        self._sleep = sleep or time.sleep

    def merge(self, dialogue: Mapping[str, Any]) -> dict[str, Any] | None:
        params = {key: dialogue.get(key) for key in _DIALOGUE_KEYS}
        for attempt in range(MAX_COMMIT_ATTEMPTS):
            try:
                with self._client_provider().session() as session:
                    row = session.execute_write(lambda tx: self._write(tx, params))
            except Exception as exc:
                if not is_deadlock(exc) or attempt >= MAX_COMMIT_ATTEMPTS - 1:
                    raise
                logger.warning(
                    "fast write deadlock, retrying (%d/%d): %s",
                    attempt + 2,
                    MAX_COMMIT_ATTEMPTS,
                    exc,
                )
                self._sleep(DEADLOCK_BACKOFF_SECONDS * (attempt + 1))
                continue
            if row is None:
                logger.warning(
                    "fast write merge returned no row dialog_id=%s",
                    dialogue.get("id"),
                )
                return None
            state = _previous_state(row)
            if row.get("uuid"):
                try:
                    self._project(str(row["uuid"]))
                except Exception as exc:
                    # The primary commit already happened; carry the committed
                    # state so the caller can still report a degraded Embedding
                    # before propagating the projection failure.
                    exc.dialogue_write_state = state  # type: ignore[attr-defined]
                    raise
            return state
        raise RuntimeError("unreachable: MAX_COMMIT_ATTEMPTS must be positive")

    @staticmethod
    def _write(tx: Any, params: Mapping[str, Any]) -> Mapping[str, Any] | None:
        # ``prev_*`` is read by the same statement, after the MERGE took the node
        # write lock, so a concurrent normal write is always visible here.
        rows = tx.run(queries.DIALOGUE_NODE_SAVE, {"dialogues": [params]}).data()
        return rows[0] if rows else None

    def _project(self, node_id: str) -> None:
        if self._outbox is None or not node_id:
            return
        # The Neo4j commit is durable. An enqueue failure propagates as the
        # caller's typed ``OutboxEnqueueError(primary_committed=True)``; it must
        # not be swallowed into a successful write.
        self._outbox(node_id)


__all__ = ["Neo4jFastDialogueWriter"]
