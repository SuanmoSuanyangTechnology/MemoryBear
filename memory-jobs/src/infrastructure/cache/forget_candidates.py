"""Maintain the Redis ``forget:candidates`` set after a memory write."""

from __future__ import annotations

import logging

from src.infrastructure.redis import RedisManager

logger = logging.getLogger(__name__)

FORGET_CANDIDATES_KEY = "forget:candidates"
_LOG_PREFIX = "[MEMORY_COUNT_SYNC]"


class RedisForgetCandidates:
    def __init__(self, redis: RedisManager) -> None:
        self._redis = redis

    def update(
        self,
        *,
        end_user_id: str,
        node_count: int,
        memory_limit: int | float,
    ) -> None:
        client = self._redis.client()
        if node_count > memory_limit:
            client.sadd(FORGET_CANDIDATES_KEY, end_user_id)
            logger.info(
                "%s 加入遗忘候选: end_user_id=%s, count=%s, limit=%s",
                _LOG_PREFIX,
                end_user_id,
                node_count,
                memory_limit,
            )
        else:
            client.srem(FORGET_CANDIDATES_KEY, end_user_id)


__all__ = ["FORGET_CANDIDATES_KEY", "RedisForgetCandidates"]