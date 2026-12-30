"""Business Redis snapshot history and renewable refresh lease."""

import json
from datetime import UTC, datetime
from uuid import UUID

from src.infrastructure.redis import RedisManager

_RELEASE_REFRESH_LOCK_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("del", KEYS[1])
end
return 0
"""


_RENEW_REFRESH_LOCK_SCRIPT = """
if redis.call("get", KEYS[1]) == ARGV[1] then
    return redis.call("expire", KEYS[1], ARGV[2])
end
return 0
"""


_WRITE_SNAPSHOT_SCRIPT = """
if redis.call("get", KEYS[1]) ~= ARGV[1] then
    return 0
end
redis.call("zadd", KEYS[2], ARGV[2], ARGV[3])
redis.call("zremrangebyrank", KEYS[2], 0, -3)
redis.call("expire", KEYS[2], ARGV[4])
return 1
"""


class RedisSnapshotStore:
    def __init__(self, redis: RedisManager):
        self.redis = redis

    @staticmethod
    def _snapshot_key(workspace: UUID) -> str:
        return f"cache:memory:workspace_statistics:v1:{workspace}"

    @staticmethod
    def _lock_key(workspace: UUID) -> str:
        return f"cache:memory:workspace_statistics:refresh_lock:v1:{workspace}"

    def history(self, workspace: UUID) -> list[dict]:
        raw = self.redis.client().zrange(self._snapshot_key(workspace), 0, 1, desc=True)
        snapshots = [json.loads(value) for value in raw]
        if any(not isinstance(row, dict) for row in snapshots):
            raise ValueError("Invalid workspace memory statistics snapshot")
        return snapshots

    def acquire(self, workspace: UUID, token: str) -> bool:
        return bool(self.redis.client().set(self._lock_key(workspace), token, nx=True, ex=120))

    def renew(self, workspace: UUID, token: str) -> bool:
        return bool(
            self.redis.client().eval(
                _RENEW_REFRESH_LOCK_SCRIPT, 1, self._lock_key(workspace), token, 120
            )
        )

    def release(self, workspace: UUID, token: str) -> None:
        self.redis.client().eval(_RELEASE_REFRESH_LOCK_SCRIPT, 1, self._lock_key(workspace), token)

    def write(self, workspace: UUID, token: str, counts: dict) -> None:
        timestamp = int(datetime.now(UTC).timestamp() * 1000)
        data = json.dumps(
            {**counts, "generated_at": timestamp}, ensure_ascii=False, separators=(",", ":")
        )
        written = self.redis.client().eval(
            _WRITE_SNAPSHOT_SCRIPT,
            2,
            self._lock_key(workspace),
            self._snapshot_key(workspace),
            token,
            timestamp,
            data,
            72 * 3600,
        )
        if not written:
            raise RuntimeError(f"Workspace statistics refresh lock lost: workspace_id={workspace}")
