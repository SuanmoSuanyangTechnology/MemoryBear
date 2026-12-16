"""Read and record the API's write-completion timestamps in backend Redis.

The key ``write_message:last_done:{end_user_id}`` is shared with the API: readers
(the implicit-profile batch) filter on it, so the graph write must advance it just
as ``write_message_task`` does, or those batches would never see a graph write.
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
    def __init__(self, redis: RedisManager) -> None:
        self._redis = redis

    def last_done(self, user_ids: list[str]) -> list[str | None] | None:
        try:
            return self._redis.client().mget(
                [last_done_key(user_id) for user_id in user_ids]
            )
        except RedisError:
            logger.warning("Cannot filter implicit profile batch by write timestamp", exc_info=True)
            return None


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
