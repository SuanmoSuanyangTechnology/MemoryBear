"""The per-owner ``memory_write`` fair lock used by RAG writes.

Same key, expiry and wait budget as the API's RAG task and its delete/merge
paths (1200s + 60s), so a lock taken here blocks those paths and vice versa.
The implementation is the SDK's fair lock, shared with the other memory-jobs
users of ``memory_write:{owner}``.

Redis unavailability degrades to writing without the lock, exactly like the
API: delete/merge cannot run without Redis either, so the window they would
have excluded does not exist while the client is down.
"""

from __future__ import annotations

import logging
from collections.abc import Callable

from redis import Redis
from redis.exceptions import RedisError
from task_bridge.redis_fair_lock import RedisFairLock

from src.application.ports.shared.lock import WriteLock

logger = logging.getLogger(__name__)

LOCK_PREFIX = "memory_write:"
LOCK_EXPIRE_SECONDS = 1200
LOCK_TIMEOUT_SECONDS = 60


class _UnlockedWriteLock(WriteLock):
    """No-op lock used only when Redis itself is unavailable."""

    def acquire(self) -> bool:
        return True

    def release(self) -> None:
        return None

    def is_valid(self) -> bool:
        # Nothing was taken, so nothing can be lost mid-flight.
        return True


class _DegradingWriteLock(WriteLock):
    """Wrap the fair lock; a Redis transport failure degrades to unlocked."""

    def __init__(self, inner: RedisFairLock) -> None:
        self._inner = inner
        self._degraded = False

    def acquire(self) -> bool:
        try:
            return bool(self._inner.acquire())
        except RedisError as exc:
            # Only availability failures degrade: delete/merge cannot take the
            # lock while Redis is down either, so the window they would have
            # excluded does not exist. Any other exception is a programming or
            # client error and must not silently bypass the lock.
            self._degraded = True
            logger.warning(
                "memory_write lock unavailable; writing without it: key=%s error=%s",
                self._inner.key,
                exc,
            )
            return True

    def release(self) -> None:
        if self._degraded:
            return
        try:
            self._inner.release()
        except Exception as exc:  # noqa: BLE001 - release is best effort
            logger.warning(
                "memory_write lock release failed: key=%s error=%s",
                self._inner.key,
                exc,
            )

    def is_valid(self) -> bool:
        # Degraded means no lease was ever taken; otherwise report the lease
        # state so the caller can abort before writing without exclusion.
        return self._degraded or self._inner.is_valid()


class MemoryWriteLockFactory:
    """Build one fair lock per owner over the business Redis client."""

    def __init__(self, client_provider: Callable[[], Redis]) -> None:
        self._client_provider = client_provider

    def __call__(self, owner_id: str) -> WriteLock:
        try:
            client = self._client_provider()
        except Exception as exc:  # noqa: BLE001 - availability degrades the lock
            logger.warning(
                "memory_write Redis client unavailable; writing without it: "
                "owner=%s error=%s",
                owner_id,
                exc,
            )
            return _UnlockedWriteLock()
        return _DegradingWriteLock(
            RedisFairLock(
                key=f"{LOCK_PREFIX}{owner_id}",
                redis_client=client,
                expire=LOCK_EXPIRE_SECONDS,
                timeout=LOCK_TIMEOUT_SECONDS,
                auto_renewal=True,
            )
        )


__all__ = [
    "LOCK_EXPIRE_SECONDS",
    "LOCK_PREFIX",
    "LOCK_TIMEOUT_SECONDS",
    "MemoryWriteLockFactory",
]