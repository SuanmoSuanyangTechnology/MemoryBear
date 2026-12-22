"""Redis coordination for expired temporary end-user cleanup.

The key prefix, TTL and write-lock timings match the API task
(``soft_delete:inflight:{end_user_id}``, 86400s, ``memory_write:{end_user_id}``)
so an old API worker draining queued messages and this service contend on the
same keys. Both use the result-backend Redis, as the API's
``get_sync_redis_client`` did.
"""

from __future__ import annotations

from task_bridge.redis_fair_lock import RedisFairLock

from src.application.ports.expired_end_user import (
    ExpiredEndUserCoordination,
    ExpiredEndUserWriteLock,
)
from src.infrastructure.lock.background_reservation import RedisBackgroundReservation
from src.infrastructure.redis import RedisManager

# ``RedisBackgroundReservation`` appends ``:{end_user_id}`` to the prefix.
_SOFT_DELETE_INFLIGHT_PREFIX = "soft_delete:inflight"
_SOFT_DELETE_INFLIGHT_TTL_SECONDS = 86400
_MEMORY_WRITE_LOCK_EXPIRE_SECONDS = 1200
_MEMORY_WRITE_LOCK_TIMEOUT_SECONDS = 60


class RedisExpiredEndUserCoordination(
    RedisBackgroundReservation, ExpiredEndUserCoordination
):
    def __init__(self, redis: RedisManager) -> None:
        super().__init__(
            redis,
            _SOFT_DELETE_INFLIGHT_PREFIX,
            _SOFT_DELETE_INFLIGHT_TTL_SECONDS,
        )
        self._redis = redis

    def write_lock(self, end_user_id: str) -> ExpiredEndUserWriteLock:
        return RedisFairLock(
            key=f"memory_write:{end_user_id}",
            redis_client=self._redis.client(),
            expire=_MEMORY_WRITE_LOCK_EXPIRE_SECONDS,
            timeout=_MEMORY_WRITE_LOCK_TIMEOUT_SECONDS,
            auto_renewal=True,
        )
