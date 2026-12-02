"""Ports for the GDS scan, graph snapshot and display events."""

from __future__ import annotations

from collections.abc import Mapping
from contextlib import AbstractContextManager
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID


class GdsCandidateReader(Protocol):
    def active_workspace_ids(self) -> list[UUID]: ...

    def active_user_ids_page(
        self, workspace_id: UUID, active_since: datetime, *, after_id: UUID | None, limit: int
    ) -> list[UUID]: ...


class GdsGraph(Protocol):
    def project(self, end_user_id: str) -> list[dict[str, Any]]: ...

    def write_scores(self, end_user_id: str) -> list[dict[str, Any]]: ...

    def clear(self, end_user_id: str) -> None: ...


class GdsGraphProvider(Protocol):
    def open(self) -> AbstractContextManager[GdsGraph]: ...


class MemoryValueEventWriter(Protocol):
    def save(self, end_user_id: str, result: Mapping[str, Any], task_id: str | None) -> None: ...
