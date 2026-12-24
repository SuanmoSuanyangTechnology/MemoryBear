"""Redis coordination for expired temporary end-user cleanup.

Two connections are intentional:

* ``soft_delete:inflight:{end_user_id}`` stays on the result-backend Redis with
  the API task's 86400s TTL, so an old API worker draining queued messages and
  the new scan share the same dedupe keyspace.
* ``memory_write:{end_user_id}`` lives on the business Redis (the same client
  as ``MemoryWriteLockFactory`` and the API write controllers), so the delete
  excludes live memory writes and vice versa.

The write-lock timings match the API task (1200s lease, 60s wait, auto-renew).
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
    def __init__(
        self,
        reservation_redis: RedisManager,
        write_lock_redis: RedisManager,
    ) -> None:
        super().__init__(
            reservation_redis,
            _SOFT_DELETE_INFLIGHT_PREFIX,
            _SOFT_DELETE_INFLIGHT_TTL_SECONDS,
        )
        self._write_lock_redis = write_lock_redis

    def write_lock(self, end_user_id: str) -> ExpiredEndUserWriteLock:
        return RedisFairLock(
            key=f"memory_write:{end_user_id}",
            redis_client=self._write_lock_redis.client(),
            expire=_MEMORY_WRITE_LOCK_EXPIRE_SECONDS,
            timeout=_MEMORY_WRITE_LOCK_TIMEOUT_SECONDS,
            auto_renewal=True,
        )
