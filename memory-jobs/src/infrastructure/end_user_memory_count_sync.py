"""Sync one end user's Neo4j node total and forget-candidate state (API parity)."""

from __future__ import annotations

import logging
from collections.abc import Callable

from src.infrastructure.cache.forget_candidates import RedisForgetCandidates
from src.infrastructure.persistence.neo4j.memory_count import Neo4jMemoryNodeCount
from src.infrastructure.persistence.postgres.end_user_memory_count import (
    PostgresEndUserMemoryCount,
)

logger = logging.getLogger(__name__)
_LOG_PREFIX = "[MEMORY_COUNT_SYNC]"


class EndUserMemoryCountSync:
    def __init__(
        self,
        *,
        counts: Neo4jMemoryNodeCount,
        store: PostgresEndUserMemoryCount,
        forget_candidates: RedisForgetCandidates,
        memory_limit_resolver: Callable[[str], int],
    ) -> None:
        self._counts = counts
        self._store = store
        self._forget_candidates = forget_candidates
        self._memory_limit_resolver = memory_limit_resolver

    def __call__(self, end_user_id: str) -> None:
        if not end_user_id:
            return
        node_count = self._counts.total(end_user_id)
        memory_node_count = self._counts.forget_candidate_count(end_user_id)
        # API parity: ``update_memory_count`` commits the authoritative count
        # before the quota lookup; a quota failure must not discard the count.
        self._store.update(end_user_id, node_count)
        memory_limit = self._memory_limit_resolver(end_user_id)
        self._forget_candidates.update(
            end_user_id=end_user_id,
            node_count=memory_node_count,
            memory_limit=memory_limit,
        )
        logger.info(
            "%s 同步完成: end_user_id=%s, count=%s",
            _LOG_PREFIX,
            end_user_id,
            node_count,
        )


__all__ = ["EndUserMemoryCountSync"]