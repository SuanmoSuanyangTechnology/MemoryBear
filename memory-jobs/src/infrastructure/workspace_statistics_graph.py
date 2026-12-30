"""Combine per-source counts using the workspace statistics fallback rules."""

import logging
from datetime import datetime

from elasticsearch import Elasticsearch

from src.infrastructure.elasticsearch import ElasticsearchManager
from src.infrastructure.persistence.elasticsearch.workspace_statistics import (
    get_community_counts,
    get_elasticsearch_short_term_counts,
    get_elasticsearch_workspace_statistics,
)
from src.infrastructure.persistence.neo4j.workspace_statistics import Neo4jWorkspaceStatistics

logger = logging.getLogger(__name__)


class WorkspaceGraphStatistics:
    def __init__(
        self, search: ElasticsearchManager, graph: Neo4jWorkspaceStatistics, backend: str
    ) -> None:
        self._search = search
        self._graph = graph
        self._backend = backend.strip().upper()

    def counts(self, users: list[str], now: datetime) -> dict[str, int]:
        client = self._search.client()
        explicit = self._graph.explicit(users)
        statistics, present = get_elasticsearch_workspace_statistics(client, users)
        emotional = sum(row["emotional_count"] for row in statistics.values())
        missing = [uid for uid in users if uid not in present]
        if missing:
            emotional += self._graph.emotional(missing)

        if self._backend not in ("ELASTIC", "NEO4J"):
            raise ValueError(f"Invalid MEMORY_READ_BACKEND {self._backend!r}")
        return {
            "EXPLICIT_MEMORY": explicit,
            "EMOTIONAL_MEMORY": emotional,
            "EPISODIC_MEMORY": self._communities(client, users),
            "SHORT_TERM_MEMORY": self._short_term(client, users, now),
        }

    def _communities(self, client: Elasticsearch, users: list[str]) -> int:
        if not users:
            return 0
        if self._backend == "NEO4J":
            return self._graph.communities(users)
        counts = get_community_counts(client, users)
        missing = [uid for uid in users if uid not in counts]
        fallback = self._graph.communities(missing) if missing else 0
        return sum(counts.values()) + fallback

    def _short_term(self, client: Elasticsearch, users: list[str], now: datetime) -> int:
        try:
            counts, present = get_elasticsearch_short_term_counts(client, users, now)
        except Exception:
            logger.warning("Short-term ES count failed; falling back to Neo4j", exc_info=True)
            counts, present = {}, set()
        missing = [uid for uid in users if uid not in present]
        fallback = self._graph.short_term(missing, now) if missing else 0
        return sum(counts.values()) + fallback
