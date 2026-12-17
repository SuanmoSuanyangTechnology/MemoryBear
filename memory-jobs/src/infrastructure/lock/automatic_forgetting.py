"""Move candidate-set members through recoverable per-user Redis leases."""

from collections.abc import Iterator
from contextlib import contextmanager
from uuid import uuid4

from task_bridge.redis_fair_lock import RedisFairLock

from src.application.ports.automatic_forgetting import AutomaticForgettingCoordination
from src.infrastructure.redis import RedisManager

_CANDIDATES = "forget:candidates"
_INFLIGHT = "forget:inflight:v2"
_TOKENS = "forget:lease:tokens"
_DEADLINES = "forget:lease:deadlines"
_KEYS = (_CANDIDATES, _INFLIGHT, _TOKENS, _DEADLINES)
_LEASE_SECONDS = 1200

_CLAIM = """
if redis.call('SISMEMBER', KEYS[2], ARGV[1]) == 1 then return 0 end
if redis.call('SMOVE', KEYS[1], KEYS[2], ARGV[1]) == 0 then return 0 end
local now = tonumber(redis.call('TIME')[1])
redis.call('HSET', KEYS[3], ARGV[1], ARGV[2])
redis.call('ZADD', KEYS[4], now + tonumber(ARGV[3]), ARGV[1])
return 1
"""

_RENEW = """
local now = tonumber(redis.call('TIME')[1])
local deadline = tonumber(redis.call('ZSCORE', KEYS[4], ARGV[1]) or '0')
if deadline <= now or redis.call('HGET', KEYS[3], ARGV[1]) ~= ARGV[2] then
    return 0
end
redis.call('HSET', KEYS[3], ARGV[1], ARGV[3])
redis.call('ZADD', KEYS[4], now + tonumber(ARGV[4]), ARGV[1])
return 1
"""

# The claim already removed its candidate. Keep any new candidate a producer
# added during execution, even when this attempt completed below the limit.
_FINISH = """
if redis.call('HGET', KEYS[3], ARGV[1]) ~= ARGV[2] then return 0 end
redis.call('HDEL', KEYS[3], ARGV[1])
redis.call('ZREM', KEYS[4], ARGV[1])
redis.call('SREM', KEYS[2], ARGV[1])
if ARGV[3] == '1' then
    redis.call('SADD', KEYS[1], ARGV[1])
end
return 1
"""

_REAP = """
local now = tonumber(redis.call('TIME')[1])
local expired = redis.call('ZRANGEBYSCORE', KEYS[4], '-inf', now, 'LIMIT', 0, ARGV[1])
for _, user in ipairs(expired) do
    redis.call('SMOVE', KEYS[2], KEYS[1], user)
    redis.call('HDEL', KEYS[3], user)
    redis.call('ZREM', KEYS[4], user)
end
return #expired
"""


class _AutomaticForgettingWriteLock(RedisFairLock):
    def ensure_valid(self) -> None:
        super().ensure_valid()
        if self.redis.get(self.key) != self.value:
            raise RuntimeError("Automatic forgetting write lock lost")


class RedisAutomaticForgetting(AutomaticForgettingCoordination):
    def __init__(self, redis: RedisManager, backend_redis: RedisManager) -> None:
        self._redis = redis
        self._backend_redis = backend_redis

    def recover_expired(self) -> int:
        return int(self._redis.client().eval(_REAP, len(_KEYS), *_KEYS, 500))

    def candidates(self) -> Iterator[str]:
        yield from self._redis.client().sscan_iter(_CANDIDATES, count=500)

    def enqueue(self, user_id: str) -> None:
        self._redis.client().sadd(_CANDIDATES, user_id)

    def claim(self, user_id: str, token: str) -> bool:
        return bool(
            self._redis.client().eval(_CLAIM, len(_KEYS), *_KEYS, user_id, token, _LEASE_SECONDS)
        )

    def start(self, user_id: str, token: str) -> str | None:
        running = f"running:{uuid4().hex}"
        return running if self._renew(user_id, token, running) else None

    def renew(self, user_id: str, token: str) -> bool:
        return self._renew(user_id, token, token)

    def _renew(self, user_id: str, token: str, replacement: str) -> bool:
        return bool(
            self._redis.client().eval(
                _RENEW, len(_KEYS), *_KEYS, user_id, token, replacement, _LEASE_SECONDS
            )
        )

    def finish(self, user_id: str, token: str, *, keep_candidate: bool) -> bool:
        return bool(
            self._redis.client().eval(
                _FINISH, len(_KEYS), *_KEYS, user_id, token, int(keep_candidate)
            )
        )

    @contextmanager
    def write_lock(self, user_id: str) -> Iterator[_AutomaticForgettingWriteLock]:
        lock = _AutomaticForgettingWriteLock(
            key=f"memory_write:{user_id}",
            redis_client=self._backend_redis.client(),
            expire=1200,
            timeout=60,
            auto_renewal=True,
        )
        with lock:
            yield lock
