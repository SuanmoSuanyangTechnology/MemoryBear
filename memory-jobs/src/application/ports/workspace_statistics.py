"""Data sources and coordination for workspace statistics snapshots."""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from src.application.ports.shared.reservation import Reservation


@dataclass(frozen=True, slots=True)
class WorkspacePage:
    counts: dict[str, int]
    profiles: list[tuple[object, UUID]]  # Metadata and owning tenant, one pair per profile.


class WorkspaceStatisticsReader(Protocol):
    def workspaces(self, after: UUID | None) -> list[UUID]: ...

    def users(self, workspace: UUID, after: UUID | None) -> list[UUID]: ...

    def read_page(self, users: list[UUID]) -> WorkspacePage: ...


class WorkspaceSceneNameLookup(Protocol):
    def own_scene_names(self, scene_ids: list[UUID], tenant_id: UUID) -> Mapping[str, str]: ...


class WorkspaceGraphReader(Protocol):
    def counts(self, users: list[str], now: datetime) -> dict[str, int]: ...


class WorkspaceReservation(Reservation, Protocol):
    def is_owner(self, subject: str, token: str) -> bool: ...


class WorkspaceSnapshotStore(Protocol):
    def history(self, workspace: UUID) -> list[dict]: ...

    def acquire(self, workspace: UUID, token: str) -> bool: ...

    def renew(self, workspace: UUID, token: str) -> bool: ...

    def release(self, workspace: UUID, token: str) -> None: ...

    def write(self, workspace: UUID, token: str, counts: dict) -> None: ...
