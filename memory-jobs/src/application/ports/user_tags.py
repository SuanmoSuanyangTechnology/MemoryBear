"""Host-owned inputs and conditional cache writes for user-card tags."""

from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from src.domain.shared.ids import TenantId


@dataclass(frozen=True, slots=True)
class TagSource:
    tenant_id: TenantId
    metadata: object
    updated_at: datetime | None
    cached_tags: object
    fingerprint: str | None
    legacy_metadata: bool


class UserTagsRepository(Protocol):
    def page(self, after_id: UUID | None, limit: int) -> list[tuple[UUID, UUID]]: ...

    def source(self, workspace_id: UUID, user_id: UUID) -> TagSource | None: ...

    def update(
        self,
        workspace_id: UUID,
        user_id: UUID,
        expected_version: datetime | None,
        tags: list[str],
        fingerprint: str,
    ) -> bool: ...
