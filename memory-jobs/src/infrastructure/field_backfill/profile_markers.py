"""Keep profile markers scoped to the lifetime of a workspace's active rounds."""

# 画像痕迹：在活跃回填轮次期间记录画像事实的变化，辅助并发保护与重试时辨别已撤回事实。

from collections.abc import Callable
from uuid import UUID

from redis.client import Pipeline

from src.infrastructure.field_backfill.backfill_state import BackfillState, workspace_prefix


class ProfileMarkers:
    def __init__(self, state: BackfillState, tenant_id: UUID, workspace_id: UUID) -> None:
        self._redis = state.client()
        scope = workspace_prefix(state.prefix, tenant_id, workspace_id)
        self._active = scope + ":active"
        self._profiles = scope + ":profiles"

    def get(self, user: UUID) -> str | None:
        return self._redis.hget(self._profiles, str(user))

    def save(self, user: UUID, marker: Callable[[], str]) -> None:
        # The row lock serializes writes. WATCH prevents recreating an orphan
        # hash if the last active task finishes before the marker is saved.
        def store(pipe: Pipeline) -> None:
            if pipe.exists(self._active):
                pipe.multi()
                pipe.hset(self._profiles, str(user), marker())

        self._redis.transaction(store, self._active)
