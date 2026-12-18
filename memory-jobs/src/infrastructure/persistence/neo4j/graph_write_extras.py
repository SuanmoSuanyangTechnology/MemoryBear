"""Neo4j reads the normal graph-write path performs outside its transaction."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

logger = logging.getLogger(__name__)

_ASSISTANT_ALIASES = """
MATCH (e:ExtractedEntity)
WHERE e.end_user_id = $end_user_id AND e.name IN $names
RETURN e.aliases AS aliases
"""

PERMANENT_MEMORY_COUNT = """
MATCH (s:Statement {end_user_id: $end_user_id})
WHERE s.delete_at IS NULL
  AND coalesce(s.is_permanent, false) = true
RETURN count(s) AS used
"""

_ALIAS_QUERY_NAMES = [
    "AI助手",
    "ai助手",
    "助手",
    "人工智能助手",
    "智能助手",
    "智能体",
    "ai assistant",
    "assistant",
]


class Neo4jAssistantAliasReader:
    """Fetch existing assistant aliases for cross-role alias cleanup."""

    def __init__(self, client_provider: Callable[[], Any]) -> None:
        self._client_provider = client_provider

    def __call__(self, end_user_id: str) -> set[str]:
        names = list(dict.fromkeys(_ALIAS_QUERY_NAMES))
        try:
            records = self._client_provider().execute_query(
                _ASSISTANT_ALIASES, end_user_id=end_user_id, names=names
            )
        except Exception as exc:  # noqa: BLE001 - API logs and continues
            logger.warning("querying Neo4j assistant aliases failed: %s", exc)
            return set()
        aliases: set[str] = set()
        for record in records or []:
            for alias in record.get("aliases") or []:
                if alias:
                    aliases.add(str(alias).strip().lower())
        return aliases


class Neo4jPermanentStatementCounter:
    def __init__(self, client_provider: Callable[[], Any]) -> None:
        self._client_provider = client_provider

    def count(self, end_user_id: str) -> int:
        records = self._client_provider().execute_query(
            PERMANENT_MEMORY_COUNT, end_user_id=end_user_id
        )
        if not records:
            return 0
        value = records[0].get("used")
        try:
            return int(value or 0)
        except (TypeError, ValueError):
            return 0


__all__ = [
    "Neo4jAssistantAliasReader",
    "Neo4jPermanentStatementCounter",
    "PERMANENT_MEMORY_COUNT",
]