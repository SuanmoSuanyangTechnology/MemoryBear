"""Port of the workspace-scoped recent activity-stats Redis cache."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Protocol


class ActivityStatsCache(Protocol):
    """Cache one extraction's activity counters under the workspace key."""

    def set_activity_stats(
        self,
        *,
        workspace_id: str,
        stats: Mapping[str, Any],
    ) -> bool: ...

    def delete_activity_stats(self, *, workspace_id: str) -> bool: ...


__all__ = ["ActivityStatsCache"]