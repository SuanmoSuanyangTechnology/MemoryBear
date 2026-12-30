"""Persistence and scan-source ports for implicit profiles and emotion suggestions."""

from datetime import datetime
from typing import Any, Protocol
from uuid import UUID

from src.application.ports.task_context import TaskScope


class ImplicitEmotionsRepository(Protocol):
    def stored_page(
        self, after_id: str | None, limit: int
    ) -> list[tuple[str, datetime | None]]: ...

    def new_page(self, after_id: UUID | None, limit: int, today: datetime) -> list[UUID]: ...

    def scope(self, user: UUID, workspace: UUID | None) -> TaskScope | None: ...

    def exists(self, user_id: str) -> bool: ...

    def save_profile(self, context: dict[str, Any], data: dict[str, object]) -> None: ...


class ImplicitSummarySource(Protocol):
    def summaries(self, end_user_id: str, limit: int) -> list[dict[str, Any]]: ...


class MemoryWriteWatermarks(Protocol):
    def last_done(self, user_ids: list[str]) -> list[str | None] | None: ...
