"""Redis reservations shared by a sweep and its single-user work items."""

from uuid import uuid4

from task_bridge.redis_fair_lock import UNLOCK_SCRIPT

from src.application.ports.shared.reservation import Reservation
from src.infrastructure.redis import RedisManager

_CLAIM = """
if redis.call('GET', KEYS[1]) == ARGV[1] then
    redis.call('SET', KEYS[1], ARGV[2], 'EX', ARGV[3])
    return 1
end
return 0
"""


class RedisBackgroundReservation(Reservation):
    def __init__(self, redis: RedisManager, key_prefix: str, ttl: int) -> None:
        self._redis = redis
        self._prefix = key_prefix
        self._ttl = ttl

    def _key(self, user_id: str) -> str:
        return f"{self._prefix}:{user_id}"

    def reserve(self, end_user_id: str, token: str) -> bool:
        return bool(self._redis.client().set(self._key(end_user_id), token, nx=True, ex=self._ttl))

    def is_owner(self, subject: str, token: str) -> bool:
        return self._redis.client().get(self._key(subject)) == token

    def start(self, end_user_id: str, token: str) -> str | None:
        running_token = f"running:{uuid4().hex}"
        return running_token if self._replace(end_user_id, token, running_token) else None

    def renew(self, end_user_id: str, token: str) -> bool:
        return self._replace(end_user_id, token, token)

    def _replace(self, end_user_id: str, token: str, replacement: str) -> bool:
        return bool(
            self._redis.client().eval(
                _CLAIM, 1, self._key(end_user_id), token, replacement, self._ttl
            )
        )

    def release(self, end_user_id: str, token: str) -> None:
        self._redis.client().eval(UNLOCK_SCRIPT, 1, self._key(end_user_id), token)
