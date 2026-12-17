"""Quota-forgetting ports, separate from manual forgetting by graph fusion."""

from collections.abc import Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Protocol
from uuid import UUID


class AutomaticForgettingWriteLock(Protocol):
    def ensure_valid(self) -> None: ...


@dataclass(frozen=True, slots=True)
class AutomaticForgettingScope:
    end_user_id: UUID
    workspace_id: UUID
    tenant_id: UUID
    release_fraction: float


@dataclass(frozen=True, slots=True)
class PendingDeletion:
    event_id: UUID
    element_id: str
    node_id: str
    label: str
    deleted_at: datetime
    content: str
    still_deleted: bool


class AutomaticForgettingGraph(Protocol):
    def active_core_count(self, user_id: str) -> int: ...

    def active_auxiliary_count(self, user_id: str) -> int: ...

    def total_active_count(self, user_id: str) -> int: ...

    def core_candidates(
        self, user_id: str, limit: int, evaluated_at_ms: int, *, isolated: bool
    ) -> list[dict[str, Any]]: ...

    def auxiliary_candidates(self, user_id: str, limit: int) -> list[dict[str, Any]]: ...

    def soft_delete(
        self, user_id: str, candidates: list[dict[str, Any]], *, isolated: bool
    ) -> list[str]: ...

    def recovery_users(self) -> Iterator[str]: ...

    def pending_deletions(self, user_id: str, limit: int) -> list[PendingDeletion]: ...

    def acknowledge_deletions(self, user_id: str, event_ids: list[UUID]) -> None: ...


class AutomaticForgettingRepository(Protocol):
    def scope(self, user_id: UUID) -> AutomaticForgettingScope | None: ...

    def audit(self, user_id: UUID, deleted: list[PendingDeletion]) -> None: ...

    def update_memory_count(self, scope: AutomaticForgettingScope, count: int) -> None: ...

    def record_display_event(
        self, user_id: UUID, operation_id: str, scanned: int, node_counts: dict[str, int]
    ) -> None: ...


class AutomaticForgettingQuota(Protocol):
    def memory_limit(self, tenant_id: UUID) -> float | None: ...


class AutomaticForgettingCoordination(Protocol):
    def recover_expired(self) -> int: ...

    def candidates(self) -> Iterator[str]: ...

    def enqueue(self, user_id: str) -> None: ...

    def claim(self, user_id: str, token: str) -> bool: ...

    def start(self, user_id: str, token: str) -> str | None: ...

    def renew(self, user_id: str, token: str) -> bool: ...

    def finish(self, user_id: str, token: str, *, keep_candidate: bool) -> bool: ...

    def write_lock(self, user_id: str) -> AbstractContextManager[AutomaticForgettingWriteLock]: ...
