"""Workspace statistics over the Neo4j home database."""

from datetime import datetime, timedelta

from src.domain.workspace_statistics import count_timeline_records
from src.infrastructure.neo4j import Neo4jManager
from src.infrastructure.persistence.neo4j.workspace_statistics_queries import (
    COMMUNITY_COUNT_QUERY,
    EXPLICIT_MEMORY_COUNTS,
    FALLBACK_STATISTICS_QUERY,
    SHORT_TERM_COUNT_QUERY,
)


class Neo4jWorkspaceStatistics:
    def __init__(self, graph: Neo4jManager) -> None:
        self._graph = graph

    def _query(self, query: str, **parameters) -> list[dict]:
        # Match the API client by using the authenticated user's home database.
        with self._graph.driver().session() as session:
            return session.run(query, **parameters).data()

    def explicit(self, users: list[str]) -> int:
        rows = self._query(EXPLICIT_MEMORY_COUNTS, end_user_ids=users)
        return sum(count_timeline_records(row) + row["semantic_count"] for row in rows)

    def emotional(self, users: list[str]) -> int:
        rows = self._query(FALLBACK_STATISTICS_QUERY, end_user_ids=users)
        return int(rows[0].get("emotional_count") or 0) if rows else 0

    def communities(self, users: list[str]) -> int:
        rows = self._query(COMMUNITY_COUNT_QUERY, ids=users)
        return rows[0]["total"] if rows else 0

    def short_term(self, users: list[str], now: datetime) -> int:
        rows = self._query(
            SHORT_TERM_COUNT_QUERY,
            end_user_ids=users,
            now=now,
            window_start=now - timedelta(hours=72),
            window_end=now + timedelta(hours=72),
        )
        return int(rows[0]["total"]) if rows else 0
