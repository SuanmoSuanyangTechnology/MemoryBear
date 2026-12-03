"""Read-only lookup of an end user's current memory privacy setting."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import select

from src.infrastructure.postgres import PostgresManager
from src.models.references import EndUser, Workspace
from src.repositories.end_user import active_users_in_workspace, active_workspace_exists


class EndUserPrivacyReadRepository:
    def __init__(self, postgres: PostgresManager) -> None:
        self.postgres = postgres

    async def get_privacy_mode(
        self, *, tenant_id: UUID, workspace_id: UUID, end_user_id: UUID
    ) -> bool | None:
        """Return the stored switch, or ``None`` outside the caller's boundary."""

        statement = select(EndUser.is_privacy_mode).where(
            EndUser.id == end_user_id,
            *active_users_in_workspace(workspace_id),
            EndUser.identity_status.in_(("temporary", "confirmed")),
            active_workspace_exists(workspace_id, Workspace.tenant_id == tenant_id),
        )
        async with self.postgres.session() as session:
            return await session.scalar(statement)


__all__ = ["EndUserPrivacyReadRepository"]
