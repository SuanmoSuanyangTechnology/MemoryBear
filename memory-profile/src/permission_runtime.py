"""权限装配：把 memory-profile 的宿主实现交给 mem_permission 公共包。

本服务只有少量租户端配置接口纳入菜单权限（temporary-memory-retention），
其余记忆面保持原契约。导入本模块即完成 ``configure()``——workspace/routes.py
经本模块取 ``require_*`` 工厂，导入顺序天然满足「装配早于装饰器」。

身份适配：``MemoryAuthMiddleware`` 写入 ``request.state.memory_context`` 的
MemoryPrincipal 只有 actor/tenant/workspace 三个 UUID；公共包判定还需要
``users.is_superuser`` 与当前空间成员行，这里查库补齐成公共包要的 user 形态。

数据库：公共包是同步 Session 协议（``db.query``），本服务主引擎是 asyncpg，
权限读取单独走一个小池子的 psycopg 同步引擎，只读不写，不碰主池。

单一数据库路径：包内 DatabaseGrantsProvider 查六表；建表与播种由
identity-service 单一 owner 负责，本服务只读，不建表不播种。
"""

from __future__ import annotations

import logging
from types import SimpleNamespace

from fastapi import HTTPException, Request, status
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

from mem_permission import runtime
from mem_permission.enforcement import (
    collect_declarations,
    require_tenant_action,
    require_tenant_menu,
    require_tenant_tab,
    validate_declarations,
)
from mem_permission.providers import DatabaseGrantsProvider, configure_provider

from src.bootstrap import get_settings
from src.middleware.auth import SOURCE_INTERNAL
from src.models.references.user_model import User
from src.models.references.workspace_member_model import WorkspaceMember
from src.models.references.workspace_model import Workspace

logger = logging.getLogger(__name__)

_SessionLocal = None


def _session_factory():
    """权限专用同步引擎：懒建、小池、只读用法（判定不写任何表）。"""
    global _SessionLocal
    if _SessionLocal is None:
        url = get_settings().async_database_url.replace("+asyncpg", "+psycopg")
        engine = create_engine(url, pool_pre_ping=True, pool_size=2, max_overflow=2)
        _SessionLocal = sessionmaker(bind=engine, autocommit=False, autoflush=False)
    return _SessionLocal


def get_db():
    db = _session_factory()()
    try:
        yield db
    finally:
        db.close()


def _denied(detail: str = "无权访问该资源") -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


def get_current_user(request: Request):
    """把网关认证出的 MemoryPrincipal 补齐成公共包要的 user 形态。

    只接受用户面（actor）；API Key 面走 scopes 契约，不进菜单权限。
    """
    context = getattr(request.state, "memory_context", None)
    if context is None or context.source != SOURCE_INTERNAL or context.actor_kind != "actor":
        raise HTTPException(status_code=401, detail="user authentication required")
    db = _session_factory()()
    try:
        user = db.get(User, context.actor_id)
    finally:
        db.close()
    if user is None or not user.is_active or user.tenant_id != context.tenant_id:
        raise _denied()
    return SimpleNamespace(
        id=user.id,
        tenant_id=user.tenant_id,
        is_superuser=bool(user.is_superuser),
        current_workspace_id=context.workspace_id,
        username=str(user.id),
    )


def current_workspace_member_guard(request: Request, user, db) -> bool:
    """调用者必须是当前空间的有效成员（租户超管按同租户放行）。"""
    # 权限专用同步会话不应占用连接直到异步业务处理或流式响应结束。
    try:
        return _check_current_workspace(user, db)
    finally:
        db.close()


def _check_current_workspace(user, db) -> bool:
    workspace = db.get(Workspace, user.current_workspace_id)
    if workspace is None or workspace.is_active is False:
        raise _denied()
    if user.is_superuser:
        if workspace.tenant_id != user.tenant_id:
            raise _denied()
        return True
    member = (
        db.query(WorkspaceMember)
        .filter(
            WorkspaceMember.user_id == user.id,
            WorkspaceMember.workspace_id == user.current_workspace_id,
            WorkspaceMember.is_active.is_(True),
        )
        .first()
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
    db = _session_factory()()
    try:
        return validate_declarations(db)
    finally:
        db.close()


__all__ = [
    "require_tenant_action",
    "require_tenant_menu",
    "require_tenant_tab",
    "validate_route_declarations",
]
