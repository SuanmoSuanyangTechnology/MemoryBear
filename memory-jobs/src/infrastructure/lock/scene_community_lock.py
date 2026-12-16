"""The API's original scene locks, on the shared business Redis database."""

from collections.abc import Callable

from redis import Redis
from task_bridge.redis_fair_lock import RedisFairLock

from src.application.ports.scene_community import SceneCommunityLocks, SceneLock


class SceneCommunityWriteLock(RedisFairLock, SceneLock):
    """Shared fair-lock implementation with an explicit scene port contract."""


class SceneCommunityRedisLocks(SceneCommunityLocks):
    def __init__(self, client_provider: Callable[[], Redis]) -> None:
        self._client_provider = client_provider

    def user_write(self, end_user_id: str) -> SceneCommunityWriteLock:
        return SceneCommunityWriteLock(
            key=f"memory_write:{end_user_id}",
            redis_client=self._client_provider(),
            expire=1800,
            timeout=60,
            auto_renewal=True,
        )

    def pending_scan(self) -> SceneCommunityWriteLock:
        return SceneCommunityWriteLock(
            key="scene_community:pending_scan_lock",
            redis_client=self._client_provider(),
            expire=300,
            timeout=0,
        )
