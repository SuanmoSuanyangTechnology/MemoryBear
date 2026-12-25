"""Read-only scope verification supplied by the field definition owner."""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID


@dataclass(frozen=True, slots=True)
class BackfillScope:
    matches: bool
    active: bool
    pending: bool


class CheckScope(Protocol):
    def __call__(
        self, tenant_id: UUID, workspace_id: UUID, run_id: str, user: UUID | None = None
    ) -> BackfillScope: ...
