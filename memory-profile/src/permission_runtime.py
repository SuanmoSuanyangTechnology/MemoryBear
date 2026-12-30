"""权限装配：把 memory-profile 的宿主实现交给 mem_permission 公共包。

本服务只有少量租户端配置接口纳入菜单权限（temporary-memory-retention），
其余记忆面保持原契约。导入本模块即完成 ``configure()``——workspace/routes.py
经本模块取 ``require_*`` 工厂，导入顺序天然满足「装配早于装饰器」。

身份适配：``MemoryAuthMiddleware`` 写入 ``request.state.memory_context`` 的
MemoryPrincipal 只有 actor/tenant/workspace 三个 UUID；公共包判定还需要
``users.is_superuser`` 与当前空间成员行，这里查库补齐成公共包要的 user 形态。

请求判权复用主引擎的短生命周期异步会话；同步引擎仅用于启动对账。

单一数据库路径：包内 DatabaseGrantsProvider 查六表；建表与播种由
identity-service 单一 owner 负责，本服务只读，不建表不播种。
"""

from __future__ import annotations

import logging
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Annotated

from fastapi import Depends, HTTPException, Request, status
from mem_permission import runtime
from mem_permission.enforcement import (
    collect_declarations,
    require_tenant_action,
    require_tenant_menu,
    require_tenant_tab,
    validate_declarations,
)
from mem_permission.providers import DatabaseGrantsProvider, configure_provider
from sqlalchemy import create_engine, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from src.bootstrap import get_settings
from src.middleware.auth import SOURCE_EXTERNAL, SOURCE_INTERNAL, MemoryPrincipal
from src.middleware.identity import require_memory_context
from src.models.references.dashboard_model import DashboardApiKey
from src.models.references.user_model import User
from src.models.references.workspace_member_model import WorkspaceMember
from src.models.references.workspace_model import Workspace

logger = logging.getLogger(__name__)


async def get_db(request: Request):
    async with request.app.state.runtime.postgres.session() as db:
        yield db


def _denied(detail: str = "无权访问该资源") -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


async def get_current_user(request: Request, db: Annotated[AsyncSession, Depends(get_db)]):
    """把网关认证出的 MemoryPrincipal 补齐成公共包要的 user 形态。

    Key 仅为资源守卫解析创建者，不替换业务层的 Key 身份。
    """
    context = getattr(request.state, "memory_context", None)
    if context is None:
        raise HTTPException(status_code=401, detail="user authentication required")
    if context.source == SOURCE_EXTERNAL and context.actor_kind == "apikey":
        now = datetime.now(UTC).replace(tzinfo=None)
        user = await db.scalar(
            select(User).join(DashboardApiKey, DashboardApiKey.created_by == User.id).where(
                DashboardApiKey.id == context.actor_id,
                DashboardApiKey.workspace_id == context.workspace_id,
                DashboardApiKey.is_active.is_(True),
                DashboardApiKey.expires_at.is_(None) | (DashboardApiKey.expires_at > now),
            )
        )
    elif context.source == SOURCE_INTERNAL and context.actor_kind == "actor":
        user = await db.get(User, context.actor_id)
    else:
        raise HTTPException(status_code=401, detail="user authentication required")
    if user is None or not user.is_active or user.tenant_id != context.tenant_id:
        raise _denied()
    request.state.is_api_key = context.actor_kind == "apikey"
    return SimpleNamespace(
        id=user.id,
        tenant_id=user.tenant_id,
        is_superuser=bool(user.is_superuser),
        current_workspace_id=context.workspace_id,
        username=str(user.id),
    )


async def current_workspace_member_guard(request: Request, user, db: AsyncSession) -> bool:
    """调用者必须是当前空间的有效成员（租户超管按同租户放行）。"""
    # 只释放权限事务；不能等到 SSE 响应结束才归还连接。
    try:
        return await _check_current_workspace(user, db)
    finally:
        await db.rollback()


async def require_api_key_workspace_member(
    request: Request,
    context: Annotated[MemoryPrincipal, Depends(require_memory_context)],
) -> None:
    """仅校验 API Key 创建者的空间成员资格，保留 SSO 原有鉴权。"""
    if context.actor_kind != "apikey":
        return
    async with request.app.state.runtime.postgres.session() as db:
        user = await get_current_user(request, db)
        await current_workspace_member_guard(request, user, db)


async def _check_current_workspace(user, db: AsyncSession) -> bool:
    workspace = await db.get(Workspace, user.current_workspace_id)
    if workspace is None or workspace.is_active is False or workspace.tenant_id != user.tenant_id:
        raise _denied()
    if user.is_superuser:
        return True
    member = await db.scalar(
        select(WorkspaceMember).where(
            WorkspaceMember.user_id == user.id,
            WorkspaceMember.workspace_id == user.current_workspace_id,
            WorkspaceMember.is_active.is_(True),
        ).limit(1)
    )
    if member is None:
        raise _denied()
    return True


runtime.configure(
    get_db=get_db,
    get_current_user=get_current_user,
    workspace_member_model=WorkspaceMember,
    logger=logger,
    service="memory-profile",
)
runtime.register_resource_guard("current_workspace", current_workspace_member_guard)
configure_provider(DatabaseGrantsProvider())


def validate_route_declarations(app) -> list[str]:
    """启动对账：本服务声明的编码必须能在目录里解析；不查其余路由的覆盖。"""
    collect_declarations(app, service="memory-profile")
    url = get_settings().async_database_url.replace("+asyncpg", "+psycopg")
    with Session(create_engine(url, poolclass=NullPool)) as db:
        return validate_declarations(db)


__all__ = [
    "require_api_key_workspace_member",
    "require_tenant_action",
    "require_tenant_menu",
    "require_tenant_tab",
    "validate_route_declarations",
]
