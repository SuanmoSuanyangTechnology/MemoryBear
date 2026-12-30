"""Read-only Neo4j repository for explicit-memory queries (T07–T10).

Query structure, parameters, filters and ordering match the monolith's
``MemoryExplicitService`` and its base-class emotion helper. Preserve existing
end-user/memory filters; do not add ownership checks, list caps or new fallback
policies as part of this execution-only migration.
"""

from __future__ import annotations

import logging
from typing import Any

from src.common.vocabulary import normalize_emotion_type_or_raw
from src.infrastructure.cypher.entity import (
    SEMANTIC_DETAIL_RECORD_QUERY,
    SEMANTIC_EXPLICIT_RECORDS_QUERY,
)
from src.infrastructure.cypher.memory_summary import (
    EPISODIC_DETAIL_RECORD_QUERY,
    EPISODIC_EMOTION_QUERY,
    EPISODIC_OVERVIEW_RECORDS_QUERY,
    EPISODIC_TOTAL_QUERY,
    build_episodic_filtered_count_query,
    build_episodic_page_query,
    build_episodic_where,
)
from src.infrastructure.neo4j import Neo4jManager

logger = logging.getLogger(__name__)

# Historical summaries may store the original Chinese labels.
EPISODIC_TYPE_ALIASES = {
    "conversation": ("对话",),
    "dialogue": ("原始对话",),
    "project_work": ("项目/工作", "项目", "工作"),
    "learning": ("学习",),
    "decision": ("决策",),
    "important_event": ("重要事件", "事件"),
}


class ExplicitMemoryRepository:
    """Neo4j read access for the explicit-memory endpoints."""

    def __init__(self, neo4j: Neo4jManager) -> None:
        self.neo4j = neo4j

    # ── T07 / T09: full lists ────────────────────────────────────────────────

    async def episodic_overview_records(self, end_user_id: str) -> list[dict[str, Any]]:
        return await self.neo4j.read_query(EPISODIC_OVERVIEW_RECORDS_QUERY, end_user_id=end_user_id)

    async def semantic_explicit_records(self, end_user_id: str) -> list[dict[str, Any]]:
        return await self.neo4j.read_query(SEMANTIC_EXPLICIT_RECORDS_QUERY, end_user_id=end_user_id)

    # ── T08: paged + filtered list ───────────────────────────────────────────

    async def episodic_total(self, end_user_id: str) -> int:
        """Unfiltered total — monolith step 1 (not affected by filters)."""
        result = await self.neo4j.read_query(EPISODIC_TOTAL_QUERY, end_user_id=end_user_id)
        return result[0]["total"] if result else 0

    def episodic_where(
        self,
        end_user_id: str,
        start_date: int | None,
        end_date: int | None,
        episodic_type: str,
    ) -> tuple[str, dict[str, Any]]:
        """Use the same inclusive UTC calendar days for the count and the page."""
        params: dict[str, Any] = {"end_user_id": end_user_id}

        if start_date is not None and end_date is not None:
            day_ms = 86_400_000
            params["start_ms"] = start_date // day_ms * day_ms
            params["end_ms"] = (end_date // day_ms + 1) * day_ms

        if episodic_type != "all":
            params["types"] = [episodic_type, *EPISODIC_TYPE_ALIASES[episodic_type]]

        return build_episodic_where(
            filter_dates="start_ms" in params, filter_type="types" in params
        ), params

    async def episodic_filtered_count(self, where_str: str, params: dict[str, Any]) -> int:
        result = await self.neo4j.read_query(
            build_episodic_filtered_count_query(where_str), **params
        )
        return result[0]["total"] if result else 0

    async def episodic_page_records(
        self,
        where_str: str,
        params: dict[str, Any],
        skip: int,
        limit: int,
    ) -> list[dict[str, Any]]:
        return await self.neo4j.read_query(
            build_episodic_page_query(where_str), **params, skip=skip, limit=limit
        )

    # ── T10: point lookups ───────────────────────────────────────────────────

    async def episodic_detail_record(
        self, end_user_id: str, memory_id: str
    ) -> dict[str, Any] | None:
        result = await self.neo4j.read_query(
            EPISODIC_DETAIL_RECORD_QUERY, memory_id=memory_id, end_user_id=end_user_id
        )
        return result[0] if result else None

    async def semantic_detail_record(
        self, end_user_id: str, memory_id: str
    ) -> dict[str, Any] | None:
        result = await self.neo4j.read_query(
            SEMANTIC_DETAIL_RECORD_QUERY, memory_id=memory_id, end_user_id=end_user_id
        )
        return result[0] if result else None

    async def episodic_emotion(self, end_user_id: str, summary_id: str) -> Any:
        """Monolith ``MemoryBaseService.extract_episodic_emotion``, verbatim."""
        try:
            result = await self.neo4j.read_query(
                EPISODIC_EMOTION_QUERY, summary_id=summary_id, end_user_id=end_user_id
            )
            if result:
                return normalize_emotion_type_or_raw(result[0].get("emotion_type"))
            return None
        except Exception:
            # Legacy detail reads still succeed when this optional lookup fails.
            logger.error("提取情景记忆情绪时出错", exc_info=True)
            return None
