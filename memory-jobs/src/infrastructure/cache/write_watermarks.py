"""Read the API's write-completion timestamps from backend Redis."""

import logging

from redis.exceptions import RedisError

from src.application.ports.implicit_emotions import MemoryWriteWatermarks
from src.infrastructure.redis import RedisManager

logger = logging.getLogger(__name__)


class RedisMemoryWriteWatermarks(MemoryWriteWatermarks):
    def __init__(self, redis: RedisManager) -> None:
        self._redis = redis

    def last_done(self, user_ids: list[str]) -> list[str | None] | None:
        try:
            return self._redis.client().mget(
                [f"write_message:last_done:{user_id}" for user_id in user_ids]
            )
        except RedisError:
            logger.warning("Cannot filter implicit profile batch by write timestamp", exc_info=True)
            return None
