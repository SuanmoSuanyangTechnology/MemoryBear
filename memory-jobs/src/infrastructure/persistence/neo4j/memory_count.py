"""Count an end user's memory nodes in Neo4j.

The API's ``sync_end_user_memory_count_from_neo4j`` counts *every* node carrying
``end_user_id`` with no ``delete_at``, not only the memory labels — that total is
what ends up in ``end_users.memory_count`` and what the dashboard shows. Counting
a different set here would make the number disagree with the API's for the same
user.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

#: API parity: ``MemoryConfigRepository.SEARCH_FOR_ALL_BATCH``, one user.
_TOTAL_NODE_COUNT = """
MATCH (n)
WHERE n.end_user_id = $end_user_id AND n.delete_at IS NULL
RETURN count(n) AS total
"""

#: API parity: ``FORGET_COUNT_ACTIVE_NODES`` (Statement/Chunk/ExtractedEntity).
_FORGET_ACTIVE_NODE_COUNT = """
MATCH (n {end_user_id: $end_user_id})
WHERE n.delete_at IS NULL
  AND (n:Statement OR n:Chunk OR n:ExtractedEntity)
RETURN count(n) AS cnt
"""


class Neo4jMemoryNodeCount:
    """Read the authoritative node total for one end user."""

    def __init__(self, client_provider: Callable[[], Any]) -> None:
        self._client_provider = client_provider

    def total(self, end_user_id: str) -> int:
        """Return the count; a missing user is a real ``0``, not a failure."""

        if not end_user_id:
            return 0
        records = self._client_provider().execute_query(
            _TOTAL_NODE_COUNT, end_user_id=end_user_id
        )
        if not records:
            return 0
        total = records[0].get("total")
        try:
            return int(total or 0)
        except (TypeError, ValueError):
            logger.warning("memory node count was not numeric: %r", total)
            return 0

    def forget_candidate_count(self, end_user_id: str) -> int:
        """Active Statement/Chunk/ExtractedEntity count used by the forget gate."""

        if not end_user_id:
            return 0
        records = self._client_provider().execute_query(
            _FORGET_ACTIVE_NODE_COUNT, end_user_id=end_user_id
        )
        if not records:
            return 0
        count = records[0].get("cnt")
        try:
            return int(count or 0)
        except (TypeError, ValueError):
            logger.warning("forget candidate node count was not numeric: %r", count)
            return 0


__all__ = ["Neo4jMemoryNodeCount"]
