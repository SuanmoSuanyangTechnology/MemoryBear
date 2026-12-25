"""Redis coordination for draft end-user cleanup.

Uses the business Redis client (``runtime.redis``, ``REDIS_DB``), never the
Celery result-backend Redis: the same ``memory_write:{end_user_id}`` fair lock
the API write/delete/merge controllers and ``MemoryWriteLockFactory`` take, so
graph deletion excludes live writes. Timings match the API task: 1200s lease,
60s wait and auto-renewal. Unlike write paths, graph deletion fails closed when
the lock cannot be acquired.
"""

from __future__ import annotations

from task_bridge.redis_fair_lock import RedisFairLock

from src.application.ports.draft_data import (
    DraftDataCoordination,
    DraftDataWriteLock,
)
from src.infrastructure.redis import RedisManager

_MEMORY_WRITE_LOCK_EXPIRE_SECONDS = 1200
_MEMORY_WRITE_LOCK_TIMEOUT_SECONDS = 60


class RedisDraftDataCoordination(DraftDataCoordination):
    def __init__(self, write_lock_redis: RedisManager) -> None:
        self._write_lock_redis = write_lock_redis

    def write_lock(self, end_user_id: str) -> DraftDataWriteLock:
        return RedisFairLock(
            key=f"memory_write:{end_user_id}",
            redis_client=self._write_lock_redis.client(),
            expire=_MEMORY_WRITE_LOCK_EXPIRE_SECONDS,
            timeout=_MEMORY_WRITE_LOCK_TIMEOUT_SECONDS,
            auto_renewal=True,
        )
