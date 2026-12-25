"""Redis cache for the re-embedding degrade check (host ``@redis_cache`` parity).

The host wraps ``should_degrade_semantic`` with ``@redis_cache(ttl=60,
prefix="reembed_degrade", id_arg="end_user_id")``. Without the cache every read
queries PostgreSQL twice; the decision also differs inside the host's freshness
window. This adapter mirrors the TTL and key scope (user + workspace + model);
cache failures always fall back to the live query.
"""

from __future__ import annotations

import json
import logging
from typing import Any
from uuid import UUID

from redis.exceptions import RedisError

from src.infrastructure.redis import RedisManager

logger = logging.getLogger(__name__)

TTL_SECONDS = 60


class RedisDegradeCache:
    def __init__(self, redis: RedisManager) -> None:
        self._redis = redis

    def _switch_key(self, workspace: str) -> str:
        return f"workspace_model_switch:{self._redis.database_name}:{workspace}"

    @staticmethod
    def _targets(raw: str | bytes | None, workspace: str, model: str) -> bool:
        if not raw:
            return False
        marker = json.loads(raw)
        return (
            isinstance(marker, dict)
            and marker.get("workspace_id") == workspace
            and marker.get("new_embedding_config_id") == model
        )

    async def prepare_switch(self, workspace_id: UUID, model_id: UUID) -> None:
        """空间提交前写入记忆服务自身的缓存，与身份服务的断点恢复标记同寿命。"""
        client = await self._redis.client()
        await client.set(f"cache:reembed_registered:{workspace_id}:{model_id}", "pending", ex=3600)

    async def switching(self, workspace_id: UUID, model_id: UUID) -> bool:
        """社区检索继续实时查重算状态，只额外核对尚未登记的切换。"""
        try:
            client = await self._redis.client()
            raw, local = await client.mget(
                self._switch_key(str(workspace_id)),
                f"cache:reembed_registered:{workspace_id}:{model_id}",
            )
            return local in ("pending", b"pending") or self._targets(
                raw, str(workspace_id), str(model_id)
            )
        except (RedisError, OSError, ValueError):
            logger.warning("reembed switch marker read failed", exc_info=True)
            return False

    async def get(self, key: str) -> bool | None:
        try:
            client = await self._redis.client()
            # 身份服务在写入空间前登记此标记，重算登记完成或回滚后清理。
            # 同一次 Redis 往返确认切换状态，旧缓存不能覆盖正在进行的切换。
            _, workspace, model = key.rsplit(":", 2)
            value, switching, registered = await client.mget(
                key,
                self._switch_key(workspace),
                f"cache:reembed_registered:{workspace}:{model}",
            )
            if registered in ("pending", b"pending") or self._targets(switching, workspace, model):
                return True
            if registered and value in (b"0", "0", 0):
                return None
        except Exception:
            logger.warning("degrade cache read failed", exc_info=True)
            return None
        if value is None:
            return None
        return value in (b"1", "1", 1)

    async def registered(self, workspace_id: UUID, model_id: UUID) -> None:
        """保护同名模型切换。覆盖旧缓存及登记期间在途请求的回填周期。"""
        try:
            client = await self._redis.client()
            await client.set(
                f"cache:reembed_registered:{workspace_id}:{model_id}", "1", ex=2 * TTL_SECONDS
            )
        except (RedisError, OSError):
            logger.warning("reembed cache invalidation failed", exc_info=True)

    async def set(self, key: str, value: bool) -> None:
        try:
            client = await self._redis.client()
            await client.set(key, b"1" if value else b"0", ex=TTL_SECONDS)
        except Exception:
            logger.warning("degrade cache write failed", exc_info=True)


def key_for(
    *, end_user_id: str, workspace_id: Any, embedding_model_id: Any
) -> str:
    return (
        f"cache:reembed_degrade:profile:{end_user_id}:"
        f"{workspace_id}:{embedding_model_id}"
    )


__all__ = ["RedisDegradeCache", "TTL_SECONDS", "key_for"]
