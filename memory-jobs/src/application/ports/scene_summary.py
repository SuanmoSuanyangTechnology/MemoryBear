"""Boundaries of SceneSummary generation and the idle sweep."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID


@dataclass(frozen=True, slots=True)
class SceneSummaryConfig:
    config_id: UUID
    tenant_id: UUID
    llm_model_id: UUID
    embedding_model_id: UUID
    scene_idle_timeout_seconds: int
    scene_min_chars_to_summary: int
    batch_trigger_count: int


class SceneSummaryConfiguration(Protocol):
    def validate_models(
        self, llm_model_id: UUID, embedding_model_id: UUID, tenant_id: UUID
    ) -> None: ...

    def is_active(self, end_user_id: str) -> bool: ...

    def load(self, config_id: str) -> SceneSummaryConfig: ...


class SceneSummaryMessages(Protocol):
    def load_interval(
        self,
        *,
        end_user_id: str,
        scene_start_message_id: str,
        close_before_message_id: str | None,
        idle_high_watermark_message_id: str | None,
        idle_timeout_seconds: int,
        max_message_chars: int,
        close_reason: str,
    ) -> dict[str, Any] | None: ...

    def scan_and_claim(
        self,
        *,
        limit: int,
        batch_size: int,
        scan_budget: int,
        after_created_at: datetime | None,
        after_id: str | None,
    ) -> dict[str, Any]: ...

    def release_claim(self, *, scene_start_message_id: str, end_user_id: str) -> None: ...


class SceneSummaryStorage(Protocol):
    def get_scene_summary_source_ids(
        self, scene_summary_id: str, end_user_id: str
    ) -> list[str] | None: ...

    def republish_scene_summary(self, scene_summary_id: str, end_user_id: str) -> None: ...

    def create_scene_summary_if_absent(self, summary: dict[str, Any]) -> Any: ...

    def count_inactive(self, end_user_id: str) -> int: ...


class SceneSummaryPrompts(Protocol):
    def summary(self, serialized_messages: str) -> str: ...


class SceneSummaryDisplay(Protocol):
    def save(self, end_user_id: str, summary: dict[str, Any]) -> None: ...


class SceneSummaryScanState(Protocol):
    """An optional Redis lock/cursor; connection failure preserves bounded PG fallback."""

    def acquire(self) -> bool: ...

    def cursor(self) -> tuple[datetime | None, str | None]: ...

    def advance(self, result: dict[str, Any]) -> None: ...

    def release(self) -> None: ...


class SceneSummaryScanStateProvider(Protocol):
    def open(self) -> SceneSummaryScanState: ...
