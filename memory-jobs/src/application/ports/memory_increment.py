"""Read workspace totals and append one history row per transaction."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID


@dataclass(frozen=True, slots=True)
class WorkspaceMemoryTotal:
    workspace_id: UUID
    workspace_name: str
    total_num: int
    end_user_count: int


@dataclass(frozen=True, slots=True)
class WorkspaceSnapshotInput:
    """A PG aggregate or the active users whose messages must be counted in ES."""

    total_num: int = 0
    end_user_count: int = 0
    rag_user_ids: list[str] | None = None


class MemoryIncrementRepository(Protocol):
    def snapshot_input(self, workspace_id: UUID) -> WorkspaceSnapshotInput: ...

    def active_workspace_totals(self) -> list[WorkspaceMemoryTotal]: ...

    def append(self, workspace_id: UUID, total_num: int) -> tuple[UUID, datetime]: ...
