"""Read and record the API's write-completion timestamps in backend Redis.

The key ``write_message:last_done:{end_user_id}`` is shared with the API: readers
(the implicit-profile batch) filter on it, so the graph write must advance it just
as ``write_message_task`` does, or those batches would never see a graph write.
Stamps written to the business Redis by earlier graph-write builds are read as a
legacy fallback until they expire.
"""

import logging
from datetime import UTC, datetime

from redis.exceptions import RedisError

from src.application.ports.implicit_emotions import MemoryWriteWatermarks
from src.domain.shared.clock import to_iso_z
from src.infrastructure.redis import RedisManager

logger = logging.getLogger(__name__)

#: API parity: ``write_message_task`` keeps the stamp for 30 days.
LAST_DONE_TTL_SECONDS = 86400 * 30


def last_done_key(end_user_id: str) -> str:
    return f"write_message:last_done:{end_user_id}"


class RedisMemoryWriteWatermarks(MemoryWriteWatermarks):
    def __init__(
        self, redis: RedisManager, legacy_redis: RedisManager | None = None
    ) -> None:
        self._redis = redis
        #: Stamps written to the business Redis before the writer was fixed.
        self._legacy_redis = legacy_redis

    def last_done(self, user_ids: list[str]) -> list[str | None] | None:
        keys = [last_done_key(user_id) for user_id in user_ids]
        try:
            primary = self._redis.client().mget(keys)
        except RedisError:
            logger.warning("Cannot filter implicit profile batch by write timestamp", exc_info=True)
            return None
        if self._legacy_redis is None:
            return primary
        try:
            legacy = self._legacy_redis.client().mget(keys)
        except RedisError:
            logger.warning(
                "Cannot read legacy implicit profile write timestamps", exc_info=True
            )
            return primary
        return [_newer_stamp(old, new) for old, new in zip(primary, legacy, strict=True)]


def _newer_stamp(primary: str | None, legacy: str | None) -> str | None:
    if primary is None:
        return legacy
    if legacy is None:
        return primary
    try:
        primary_time = datetime.fromisoformat(primary)
        legacy_time = datetime.fromisoformat(legacy)
    except (TypeError, ValueError):
        return primary
    return primary if primary_time >= legacy_time else legacy


class RedisWriteWatermarkWriter:
    """Advance one end user's write-completion stamp after a committed write."""

    def __init__(self, redis: RedisManager) -> None:
        self._redis = redis

    def mark_done(self, end_user_id: str) -> None:
        """Record "now" for ``end_user_id``.

        A missing Redis never fails the write: the graph is already durable, and a
        downstream batch simply treats the user as having no recent write.
        """

        if not end_user_id:
            return
        try:
            self._redis.client().set(
                last_done_key(end_user_id),
                to_iso_z(datetime.now(UTC)),
                ex=LAST_DONE_TTL_SECONDS,
            )
        except RedisError:
            logger.warning(
                "write_completion stamp failed: end_user=%s", end_user_id, exc_info=True
            )
