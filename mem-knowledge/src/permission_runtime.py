"""知识库分块权限的宿主装配：只读身份表与权限表，由公共包完成判定。"""

from __future__ import annotations

import logging
from collections.abc import Iterator

from fastapi import Depends, HTTPException, Request, status
from mem_permission import runtime
from mem_permission.providers import DatabaseGrantsProvider, configure_provider
from sqlalchemy import Boolean, Column, String, Uuid
from sqlalchemy.orm import DeclarativeBase, Session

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


def get_sync_db(request: Request):
    """请求级同步会话，供权限公共包查询目录与授权。"""

    db_runtime = request.app.state.runtime
    with db_runtime.database.sync_session() as session:
        yield session


def get_permission_user(
    principal: Principal = Depends(get_principal),
    db: Session = Depends(get_sync_db),
) -> _User:
    user = (
        db.query(_User)
        .filter_by(
            id=principal.actor_id,
            tenant_id=principal.tenant_id,
            is_active=True,
        )
        .first()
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
        get_db=get_sync_db,
        get_current_user=get_permission_user,
        workspace_member_model=_Member,
        service="mem-knowledge",
        logger=logging.getLogger(__name__),
        grants_provider=provider,
    )
    configure_provider(provider)


__all__ = ["configure_permission_runtime", "get_sync_db", "get_permission_user"]
