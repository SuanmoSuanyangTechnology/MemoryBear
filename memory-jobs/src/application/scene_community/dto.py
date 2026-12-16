"""Results retain the original API task's fields at the serialization boundary."""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class SceneCommunityResult:
    data: dict[str, Any]


@dataclass(slots=True)
class SceneCommunityScanReport:
    pages: int = 0
    candidates: int = 0
    skipped: int = 0
    dispatched: int = 0
    dispatch_failed: int = 0
    skipped_due_to_lock: bool = False
