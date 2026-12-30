"""模型管理权限：独立元数据只读映射身份表，不参与业务建表或播种。"""
import logging

from fastapi import Depends, HTTPException
from mem_permission import runtime
from mem_permission.providers import DatabaseGrantsProvider, configure_provider
from sqlalchemy import Boolean, Column, String, Uuid, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import DeclarativeBase

from .api.dependencies import Principal, get_async_db, get_principal


class _IdentityRead(DeclarativeBase):
    pass


class _User(_IdentityRead):
    __tablename__ = 'users'
    id = Column(Uuid, primary_key=True)
    tenant_id = Column(Uuid)
    is_active = Column(Boolean)
    is_superuser = Column(Boolean)


class _Member(_IdentityRead):
    __tablename__ = 'workspace_members'
    user_id = Column(Uuid, primary_key=True)
    workspace_id = Column(Uuid, primary_key=True)
    role = Column(String)
    is_active = Column(Boolean)


async def get_permission_user(
    principal: Principal = Depends(get_principal), db: AsyncSession = Depends(get_async_db),
) -> _User:
    user = await db.scalar(select(_User).filter_by(
        id=principal.actor_id, tenant_id=principal.tenant_id, is_active=True,
    ))
    if user is None:
        raise HTTPException(status_code=401, detail='Could not validate credentials')
    user.current_workspace_id = principal.workspace_id
    return user


def configure_permission_runtime() -> None:
    provider = DatabaseGrantsProvider()
    runtime.configure(
        get_db=get_async_db, get_current_user=get_permission_user,
        workspace_member_model=_Member, service='model-service',
        logger=logging.getLogger(__name__), grants_provider=provider,
    )
    configure_provider(provider)
