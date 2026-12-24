"""知识库分块权限的宿主装配：只读身份表与权限表，由公共包完成判定。"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator

from fastapi import Depends, HTTPException, Request, status
from mem_permission import runtime
from mem_permission.enforcement import mark_permission_session
from mem_permission.providers import DatabaseGrantsProvider, configure_provider
from sqlalchemy import Boolean, Column, String, Uuid, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase

from .api.dependencies import Principal, get_principal


class _IdentityRead(DeclarativeBase):
    pass


class _User(_IdentityRead):
    __tablename__ = "users"
    id = Column(Uuid, primary_key=True)
    tenant_id = Column(Uuid)
    is_active = Column(Boolean)
    is_superuser = Column(Boolean)


class _Member(_IdentityRead):
    __tablename__ = "workspace_members"
    user_id = Column(Uuid, primary_key=True)
    workspace_id = Column(Uuid, primary_key=True)
    role = Column(String)
    is_active = Column(Boolean)


async def get_permission_db(request: Request) -> AsyncIterator[AsyncSession]:
    """复用业务异步引擎，权限查询使用独立会话。"""

    db_runtime = request.app.state.runtime
    async with db_runtime.database.async_session() as session:
        mark_permission_session(session)
        yield session


async def get_permission_user(
    principal: Principal = Depends(get_principal),
    db: AsyncSession = Depends(get_permission_db),
) -> _User:
    user = await db.scalar(
        select(_User).filter_by(
            id=principal.actor_id,
            tenant_id=principal.tenant_id,
            is_active=True,
        )
    )
    if user is None:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
        )
    user.current_workspace_id = principal.workspace_id
    return user


def configure_permission_runtime() -> None:
    provider = DatabaseGrantsProvider()
    runtime.configure(
        get_db=get_permission_db,
        get_current_user=get_permission_user,
        workspace_member_model=_Member,
        service="mem-knowledge",
        logger=logging.getLogger(__name__),
        grants_provider=provider,
    )
    configure_provider(provider)


__all__ = ["configure_permission_runtime", "get_permission_db", "get_permission_user"]
