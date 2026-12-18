"""Read the Dialogue emotions the fast path stored, for the hand-shake.

The normal write asks once, before its commit, whether the fast path already
stored emotions for the dialogues it is about to write. It never waits or polls:
a fast write that lands later is covered by the post-commit hand-shake, which
uses the pre-write state the commit records.

Two API rules are load-bearing here and easy to "fix" wrongly:

* the query does not filter ``delete_at`` — ``DIALOGUE_NODE_SAVE`` never clears
  that property, so a slot that was soft-deleted and then fast-written again is
  current content still carrying the flag; filtering would misread it as absent;
* a node that exists but is not ``write_mode='fast'`` has been taken over by the
  normal path, so its emotion is either empty or belongs to older content and
  must not be inherited.
"""

from __future__ import annotations

import logging
from collections.abc import Callable, Sequence
from typing import Any

from src.domain.write_emotion import (
    FAST_WRITE_MODE,
    DialogueEmotionFetchResult,
    DialogueEmotionRow,
)

logger = logging.getLogger(__name__)

#: API parity: ``DialogRepository.get_dialogue_emotions``.
_FETCH_EMOTIONS = """
MATCH (d:Dialogue)
WHERE d.id IN $dialogue_ids AND d.end_user_id = $end_user_id
RETURN d.id AS id,
       d.emotion AS emotion,
       d.emotion_score AS emotion_score,
       d.write_mode AS write_mode
"""


class Neo4jDialogueEmotions:
    """One batch read of the emotion values per Dialogue id."""

    def __init__(self, client_provider: Callable[[], Any]) -> None:
        self._client_provider = client_provider

    def fetch(
        self, *, end_user_id: str, dialogue_ids: Sequence[str]
    ) -> DialogueEmotionFetchResult:
        """Return the fast rows, the superseded ids and the ids not yet stored."""

        ids = list(dict.fromkeys(dialogue_ids))
        if not ids:
            return DialogueEmotionFetchResult()
        if not end_user_id:
            return DialogueEmotionFetchResult(unresolved_ids=tuple(ids))

        try:
            # Neo4jManager.execute_query runs in a READ session against the
            # configured database and returns rows as dicts.
            records = self._client_provider().execute_query(
                _FETCH_EMOTIONS,
                dialogue_ids=ids,
                end_user_id=end_user_id,
            )
        except Exception as exc:  # noqa: BLE001 - a miss only costs inheritance
            # An unreadable answer is reported as "every id unresolved", which is
            # what the API does: the post-commit hand-shake still covers the user.
            logger.debug(
                "dialogue emotion query failed: error=%s", type(exc).__name__
            )
            return DialogueEmotionFetchResult(unresolved_ids=tuple(ids), query_failed=True)

        found = {
            str(record["id"]): DialogueEmotionRow(
                emotion=record.get("emotion"),
                emotion_score=record.get("emotion_score"),
                write_mode=record.get("write_mode"),
            )
            for record in records
            if record.get("id")
        }

        rows: dict[str, DialogueEmotionRow] = {}
        superseded: list[str] = []
        unresolved: list[str] = []
        for dialogue_id in ids:
            row = found.get(dialogue_id)
            if row is None:
                unresolved.append(dialogue_id)
            elif row.write_mode == FAST_WRITE_MODE:
                rows[dialogue_id] = row
            else:
                superseded.append(dialogue_id)

        return DialogueEmotionFetchResult(
            rows=rows,
            superseded_ids=tuple(superseded),
            unresolved_ids=tuple(unresolved),
        )


__all__ = ["Neo4jDialogueEmotions"]
