"""GDS reservations and the API-compatible fair user write lock.

Inflight reservations stay on the result-backend Redis to share the keyspace with
the API scanner, while ``memory_write:*`` uses the business Redis shared by the
other per-user write and delete locks.
"""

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
    def __init__(self, reservation_client: Redis, write_lock_client: Redis) -> None:
        self._reservation_client = reservation_client
        self._write_lock_client = write_lock_client

    def reserve(self, end_user_id: str, token: str, ttl: int) -> bool:
        return bool(
            self._reservation_client.set(
                _INFLIGHT_KEY.format(end_user_id=end_user_id), token, nx=True, ex=ttl
            )
        )

    def current_token(self, end_user_id: str) -> str | None:
        return self._reservation_client.get(_INFLIGHT_KEY.format(end_user_id=end_user_id))

    def release(self, end_user_id: str, token: str) -> None:
        self._reservation_client.eval(
            UNLOCK_SCRIPT, 1, _INFLIGHT_KEY.format(end_user_id=end_user_id), token
        )

    def write_lock(self, end_user_id: str) -> RedisGdsWriteLock:
        return RedisGdsWriteLock(
            key=f"memory_write:{end_user_id}",
            redis_client=self._write_lock_client,
            expire=600,
            timeout=30,
            auto_renewal=True,
        )


class RedisGdsCoordinationProvider(UserCoordinationProvider):
    def __init__(self, reservation_redis: RedisManager, write_lock_redis: RedisManager) -> None:
        self._reservation_redis = reservation_redis
        self._write_lock_redis = write_lock_redis

    def connect(self) -> RedisGdsCoordination | None:
        # Only client construction is best effort. GET/SET failures must reach the caller.
        try:
            return RedisGdsCoordination(
                self._reservation_redis.client(),
                self._write_lock_redis.client(),
            )
        except Exception:
            logger.exception("GDS Redis client unavailable")
            return None
