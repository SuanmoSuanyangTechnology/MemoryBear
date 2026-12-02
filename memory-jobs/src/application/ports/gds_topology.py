"""Ports for the GDS scan, graph snapshot and per-user coordination."""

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


class GdsWriteLock(Protocol):
    def acquire(self) -> bool: ...

    def release(self) -> None: ...


class GdsCoordination(Protocol):
    def reserve(self, end_user_id: str, token: str, ttl: int) -> bool: ...

    def current_token(self, end_user_id: str) -> str | None: ...

    def release(self, end_user_id: str, token: str) -> None: ...

    def write_lock(self, end_user_id: str) -> GdsWriteLock: ...


class GdsCoordinationProvider(Protocol):
    def connect(self) -> GdsCoordination | None: ...


class GdsGraph(Protocol):
    def project(self, end_user_id: str) -> list[dict[str, Any]]: ...

    def write_scores(self, end_user_id: str) -> list[dict[str, Any]]: ...

    def clear(self, end_user_id: str) -> None: ...


class GdsGraphProvider(Protocol):
    def open(self) -> AbstractContextManager[GdsGraph]: ...


class MemoryValueEventWriter(Protocol):
    def save(self, end_user_id: str, result: Mapping[str, Any], task_id: str | None) -> None: ...
