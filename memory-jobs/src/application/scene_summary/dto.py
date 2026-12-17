"""Results rendered by the common task serialization registry."""

from dataclasses import dataclass
from typing import Any


@dataclass(frozen=True, slots=True)
class SceneSummaryResult:
    values: dict[str, Any]


@dataclass(frozen=True, slots=True)
class SceneSummaryScanReport:
    values: dict[str, Any]
