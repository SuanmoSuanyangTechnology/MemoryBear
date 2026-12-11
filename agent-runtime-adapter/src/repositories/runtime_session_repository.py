"""Data access for the ``runtime_sessions`` binding table."""

from __future__ import annotations

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..models.runtime_session import RuntimeSession


class RuntimeSessionRepository:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def add(self, row: RuntimeSession) -> None:
        self._session.add(row)
        await self._session.commit()

    async def remove(self, row: RuntimeSession) -> None:
        await self._session.delete(row)
        await self._session.commit()

    async def commit(self) -> None:
        await self._session.commit()

    async def get_by_id(self, runtime_session_id: str) -> RuntimeSession | None:
        statement = select(RuntimeSession).where(RuntimeSession.id == runtime_session_id)
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def get_for_owner(
        self,
        runtime_session_id: str,
        *,
        tenant_id: str,
        workspace_id: str,
        user_id: str,
    ) -> RuntimeSession | None:
        statement = select(RuntimeSession).where(
            RuntimeSession.id == runtime_session_id,
            RuntimeSession.tenant_id == tenant_id,
            RuntimeSession.workspace_id == workspace_id,
            RuntimeSession.user_id == user_id,
        )
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def get_app_binding(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        app_id: str,
        app_release_id: str,
        external_key: str,
    ) -> RuntimeSession | None:
        statement = select(RuntimeSession).where(
            RuntimeSession.tenant_id == tenant_id,
            RuntimeSession.workspace_id == workspace_id,
            RuntimeSession.app_id == app_id,
            RuntimeSession.app_release_id == app_release_id,
            RuntimeSession.external_key == external_key,
        )
        return (await self._session.execute(statement)).scalar_one_or_none()

    async def list_for_owner(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        user_id: str,
    ) -> list[RuntimeSession]:
        statement = (
            select(RuntimeSession)
            .where(
                RuntimeSession.tenant_id == tenant_id,
                RuntimeSession.workspace_id == workspace_id,
                RuntimeSession.user_id == user_id,
            )
            .order_by(RuntimeSession.updated_at.desc())
        )
        return list((await self._session.execute(statement)).scalars())
