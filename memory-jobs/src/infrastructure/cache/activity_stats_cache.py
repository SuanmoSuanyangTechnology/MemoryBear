"""Workspace-scoped recent activity-stats cache in Redis (API parity).

Mirrors ``api/app/cache/memory/activity_stats_cache.py``: the same key prefix,
JSON payload shape and 24-hour expiry. Failures only log and return ``False``.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Mapping
from typing import Any

from src.application.ports.write.stats import ActivityStatsCache
from src.domain.shared.clock import to_iso_z, utc_now_naive
from src.infrastructure.redis import RedisManager

logger = logging.getLogger(__name__)

#: 24h expiry, matching the API cache.
ACTIVITY_STATS_CACHE_EXPIRE = 86400
PREFIX = "cache:memory:activity_stats"


def activity_stats_key(workspace_id: str) -> str:
    return f"{PREFIX}:by_workspace:{workspace_id}"


class RedisActivityStatsCache(ActivityStatsCache):
    def __init__(self, redis: RedisManager) -> None:
        self._redis = redis

    def set_activity_stats(
        self,
        *,
        workspace_id: str,
        stats: Mapping[str, Any],
    ) -> bool:
        try:
            key = activity_stats_key(workspace_id)
            payload = {
                "stats": dict(stats),
                "generated_at": to_iso_z(utc_now_naive()),
                "workspace_id": workspace_id,
                "cached": True,
            }
            value = json.dumps(payload, ensure_ascii=False)
            self._redis.client().set(key, value, ex=ACTIVITY_STATS_CACHE_EXPIRE)
            logger.info(
                "设置活动统计缓存成功: %s, 过期时间: %s秒",
                key,
                ACTIVITY_STATS_CACHE_EXPIRE,
            )
            return True
        except Exception as exc:  # noqa: BLE001 - cache is best effort
            logger.error("设置活动统计缓存失败: %s", exc, exc_info=True)
            return False

    def delete_activity_stats(self, *, workspace_id: str) -> bool:
        try:
            key = activity_stats_key(workspace_id)
            result = self._redis.client().delete(key)
            logger.info("删除活动统计缓存: %s, 结果: %s", key, result)
            return int(result or 0) > 0
        except Exception as exc:  # noqa: BLE001 - cache is best effort
            logger.error("删除活动统计缓存失败: %s", exc, exc_info=True)
            return False


__all__ = [
    "ACTIVITY_STATS_CACHE_EXPIRE",
    "PREFIX",
    "RedisActivityStatsCache",
    "activity_stats_key",
]