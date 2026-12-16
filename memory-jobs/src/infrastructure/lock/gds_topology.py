"""GDS reservations and the API-compatible fair user write lock."""

from __future__ import annotations

import logging

from redis import Redis
from task_bridge.redis_fair_lock import UNLOCK_SCRIPT, RedisFairLock

from src.application.ports.shared.coordination import (
    UserCoordination,
    UserCoordinationProvider,
)
from src.application.ports.shared.lock import WriteLock
from src.infrastructure.redis import RedisManager

logger = logging.getLogger(__name__)
_INFLIGHT_KEY = "gds_topology:inflight:{end_user_id}"


class RedisGdsWriteLock(RedisFairLock, WriteLock):
    """Use the shared fair lock for the GDS write-lock port."""


class RedisGdsCoordination(UserCoordination):
    def __init__(self, client: Redis) -> None:
        self._client = client

    def reserve(self, end_user_id: str, token: str, ttl: int) -> bool:
        return bool(
            self._client.set(_INFLIGHT_KEY.format(end_user_id=end_user_id), token, nx=True, ex=ttl)
        )

    def current_token(self, end_user_id: str) -> str | None:
        return self._client.get(_INFLIGHT_KEY.format(end_user_id=end_user_id))

    def release(self, end_user_id: str, token: str) -> None:
        self._client.eval(UNLOCK_SCRIPT, 1, _INFLIGHT_KEY.format(end_user_id=end_user_id), token)

    def write_lock(self, end_user_id: str) -> RedisGdsWriteLock:
        return RedisGdsWriteLock(
            key=f"memory_write:{end_user_id}",
            redis_client=self._client,
            expire=600,
            timeout=30,
            auto_renewal=True,
        )


class RedisGdsCoordinationProvider(UserCoordinationProvider):
    def __init__(self, redis: RedisManager) -> None:
        self._redis = redis

    def connect(self) -> RedisGdsCoordination | None:
        # Only client construction is best effort. GET/SET failures must reach the caller.
        try:
            client = self._redis.client()
            return RedisGdsCoordination(client) if client is not None else None
        except Exception:
            logger.exception("GDS Redis client unavailable")
            return None
