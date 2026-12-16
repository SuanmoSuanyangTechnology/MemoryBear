"""PostgreSQL writes for the end-user privacy mode setting."""

from __future__ import annotations

from uuid import UUID

from sqlalchemy import update

from src.infrastructure.postgres import PostgresManager
from src.models.references import EndUser, Workspace
from src.repositories.end_user import active_users_in_workspace, active_workspace_exists


class EndUserPrivacyRepository:
    def __init__(self, postgres: PostgresManager) -> None:
        self.postgres = postgres

    async def set_privacy_mode(
        self, *, tenant_id: UUID, workspace_id: UUID, end_user_id: UUID, is_privacy_mode: bool
    ) -> bool | None:
        statement = (
            update(EndUser)
            .where(
                EndUser.id == end_user_id,
                *active_users_in_workspace(workspace_id),
                EndUser.identity_status.in_(("temporary", "confirmed")),
                active_workspace_exists(workspace_id, Workspace.tenant_id == tenant_id),
            )
            .values(is_privacy_mode=is_privacy_mode)
            .returning(EndUser.is_privacy_mode)
        )
        async with self.postgres.session() as session:
            stored_mode = await session.scalar(statement)
            if stored_mode is not None:
                await session.commit()
            return stored_mode
