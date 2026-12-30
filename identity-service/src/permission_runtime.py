"""权限部署装配：把本服务的宿主实现交给公共包。

单一数据库路径：两版都用包内 DatabaseGrantsProvider 查六张权限表。
版本差异只在播种输入：本服务是建表+播种的单一 owner，启动时按包内
base.json 幂等播种（见 bootstrap_permission_catalog）；企业部署的完整目录
由高权限宿主（premium/ops）播种，本服务只读。

必须在导入任何路由模块之前调用 `configure_permission_runtime()`：路由装饰期
就要拿到身份与数据库依赖，晚注入会拿到占位函数并在调用时报错。
"""

from __future__ import annotations

import logging
import os
import uuid
from typing import Any, Callable

from fastapi import Depends, HTTPException, Request, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from mem_permission import runtime
from mem_permission.enforcement import (
    collect_declarations,
    find_unregistered_routes,
    require_tenant_action,
    validate_declarations,
)
from mem_permission.providers import DatabaseGrantsProvider, configure_provider

from src.core.deps import get_permission_user as get_current_user
from src.db import get_async_db
from src.models.api_key_model import ApiKey
from src.models.user_model import User
from src.models.tenant_model import Tenants
from src.models.workspace_model import Workspace, WorkspaceMember, WorkspaceRole

logger = logging.getLogger(__name__)

# 受控前缀：只有这三个租户 router 需要权限声明。/internal/*、/token、/refresh、
# /logout、/jwks、/setup 与公开邀请校验属于内部或匿名面，不在其中。
CONTROLLED_PREFIXES: tuple[str, ...] = (
    "/api/users",
    "/api/workspaces",
    "/api/apikeys",
)


# ─── 对象级守卫 ─────────────────────────────────────────────────────────
#
# 菜单/页签/按钮只回答「能不能做这类操作」；守卫回答「这条记录是不是你的」。
# 两者必须都过，否则有按钮权限的人能改别的空间的数据。


def _denied(detail: str = "无权访问该资源") -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


def _current_workspace(user: User):
    workspace_id = getattr(user, "current_workspace_id", None)
    if workspace_id is None:
        raise _denied("未选择工作空间")
    return workspace_id


async def _active_member(db: AsyncSession, user_id: uuid.UUID, workspace_id: uuid.UUID):
    return await db.scalar(select(WorkspaceMember).where(
        WorkspaceMember.user_id == user_id,
        WorkspaceMember.workspace_id == workspace_id,
        WorkspaceMember.is_active.is_(True),
    ))


async def current_workspace_member_guard(request: Request, user: User, db: AsyncSession) -> bool:
    """调用者必须是当前空间的有效成员（租户超管按同租户放行）。"""
    workspace_id = _current_workspace(user)
    workspace = await db.get(Workspace, workspace_id)
    if workspace is None:
        raise _denied()
    if getattr(user, "is_superuser", False):
        return workspace.tenant_id == user.tenant_id
    return await _active_member(db, user.id, workspace_id) is not None


async def api_key_guard(request: Request, user: User, db: AsyncSession) -> bool:
    """目标 API Key 必须属于调用者当前空间。"""
    workspace_id = _current_workspace(user)
    key_id = request.path_params.get("api_key_id")
    if key_id is None:
        return await current_workspace_member_guard(request, user, db)
    key = await db.get(ApiKey, uuid.UUID(str(key_id)))
    if key is None or key.workspace_id != workspace_id:
        raise _denied()
    return True


async def target_user_guard(request: Request, user: User, db: AsyncSession) -> bool:
    """目标用户必须同租户；读自己的资料不受空间外菜单限制。"""
    user_id = request.path_params.get("user_id")
    if user_id is None:
        return True
    target_id = uuid.UUID(str(user_id))
    if target_id == user.id:
        return True
    target = await db.scalar(
        select(User).where(User.id == target_id, User.tenant_id == user.tenant_id)
    )
    if target is None:
        raise _denied()
    tenant = await db.get(Tenants, target.tenant_id)
    if tenant is not None and not tenant.is_active:
        raise _denied()
    return True


async def target_workspace_guard(request: Request, user: User, db: AsyncSession) -> bool:
    """路径里的目标空间必须可访问（切换空间用）。"""
    workspace_id = request.path_params.get("workspace_id")
    if workspace_id is None:
        return True
    workspace = await db.get(Workspace, uuid.UUID(str(workspace_id)))
    if workspace is None or workspace.tenant_id != user.tenant_id:
        raise _denied()
    if getattr(user, "is_superuser", False):
        return True
    return await _active_member(db, user.id, workspace.id) is not None


async def _target_member_workspace(request: Request, db: AsyncSession):
    """从成员行反查目标空间：改角色/移除成员可能作用于非当前空间。"""
    member_id = request.path_params.get("member_id")
    if member_id is not None:
        member = await db.get(WorkspaceMember, uuid.UUID(str(member_id)))
        return member.workspace_id if member is not None else None
    return None


async def _member_updates(request: Request) -> list:
    try:
        payload = await request.json()
    except Exception:  # noqa: BLE001 - 读不到 body 时按拒绝处理
        return []
    return payload if isinstance(payload, list) else []


def target_member_action(
    action_code: str,
    menu_code: str = "tenant.settings_members",
    tab_code: str | None = None,
) -> Callable:
    """按「目标成员所在空间」判角色，再判按钮，最后校验成员归属。

    成员管理页改的是被展示那个空间的角色，可能不是调用者当前空间，所以不能用
    当前空间的角色判定；租户超管按同租户放行。默认挂成员管理菜单直属按钮，
    修改角色与移出空间也允许用户管理的同名按钮，仍按目标空间判定。
    """
    alternatives = (
        (("tenant.settings_users", None, action_code),)
        if menu_code == "tenant.settings_members" and tab_code is None
        and action_code in {"role_update", "remove"} else ()
    )

    async def _dep(
        request: Request,
        current_user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_async_db),
    ):
        from mem_permission.constants import ROLE_SCOPE_TENANT
        from mem_permission.enforcement import PermissionDeniedError, _authorize_async, _check_async

        targets: set = set()
        ws = await _target_member_workspace(request, db)
        if ws is not None:
            targets.add(ws)
        else:
            # 批量改角色：逐条按目标成员所在空间判定，任一条越权即整体拒绝，
            # 不能只看第一条就放行其余。
            for item in await _member_updates(request):
                if not isinstance(item, dict) or not item.get("id"):
                    raise _denied()
                try:
                    member = await db.get(WorkspaceMember, uuid.UUID(str(item["id"])))
                except (TypeError, ValueError):
                    raise _denied()
                if member is None:
                    raise _denied()
                targets.add(member.workspace_id)
        if not targets:
            raise _denied()

        for workspace_id in targets:
            workspace = await db.get(Workspace, workspace_id)
            if workspace is None or workspace.tenant_id != current_user.tenant_id:
                raise _denied()

            if getattr(current_user, "is_superuser", False):
                role_key = "tenant_admin"
            else:
                member = await _active_member(db, current_user.id, workspace_id)
                if member is None:
                    raise _denied()
                role_key = (
                    "space_admin"
                    if getattr(member.role, "value", member.role) == WorkspaceRole.manager.value
                    else "space_member"
                )
            try:
                await _authorize_async(
                    ROLE_SCOPE_TENANT, db, current_user, menu_code, tab_code, action_code,
                    target_tenant_role=role_key,
                )
            except PermissionDeniedError:
                if not alternatives:
                    raise
                await _check_async(db, ROLE_SCOPE_TENANT, role_key, *alternatives[0])
        return current_user

    setattr(
        _dep,
        "__permission_spec__",
        {
            "scope": "tenant",
            "menu_code": menu_code,
            "tab_code": tab_code,
            "action_code": action_code,
            "resource_guard": "target_member",
            "alternatives": alternatives,
            "declared_at": "permission_runtime.py:target_member_action",
        },
    )
    return _dep


def self_or_tenant_menu(menu_code: str) -> Callable:
    """读自己的资料不受菜单权限限制，读别人只要求菜单授予（只读语义）。

    读接口不挂按钮层：设计约定「只授菜单/页签 = 只读放行，不自动创造按钮授权」，
    GET 按菜单层判定，写操作才用 require_tenant_action。

    用户详情既服务用户管理页，也服务「查看我自己」。未进入任何空间的普通成员
    没有 tenant.settings_users 菜单，若一律按菜单判定，他连自己的资料都读不到。
    """

    async def _dep(
        request: Request,
        current_user: User = Depends(get_current_user),
        db: AsyncSession = Depends(get_async_db),
    ):
        from mem_permission.constants import ROLE_SCOPE_TENANT
        from mem_permission.enforcement import _check_async, resolve_tenant_role_async

        user_id = request.path_params.get("user_id")
        if user_id is not None and uuid.UUID(str(user_id)) == current_user.id:
            return current_user
        await target_user_guard(request, current_user, db)
        role_key = await resolve_tenant_role_async(db, current_user)
        await _check_async(db, ROLE_SCOPE_TENANT, role_key, menu_code, None, None)
        return current_user

    setattr(
        _dep,
        "__permission_spec__",
        {
            "scope": "tenant",
            "menu_code": menu_code,
            "tab_code": None,
            "action_code": None,
            "resource_guard": "target_user",
            "declared_at": "permission_runtime.py:self_or_tenant_menu",
        },
    )
    return _dep


def require_tenant_admin(user: User) -> User:
    """空间外管理动作仍要求租户超管（与既有 get_current_superuser 同口径）。"""

    if not getattr(user, "is_superuser", False):
        raise _denied("只有租户管理员才能执行此操作")
    return user


def _target_member_guard(request: Request, user: User, db: Session) -> bool:
    """target_member_action 已按目标空间判过角色与归属，这里只做登记占位。

    守卫名必须可解析，否则启动对账会把这两条路由报成「守卫未注册」；真实判定
    在依赖内部完成（目标空间可能不是调用者当前空间，通用守卫表达不了）。
    """

    return True


def _register_guards() -> None:
    runtime.register_resource_guard("current_workspace", current_workspace_member_guard)
    runtime.register_resource_guard("api_key", api_key_guard)
    runtime.register_resource_guard("target_user", target_user_guard)
    runtime.register_resource_guard("target_workspace", target_workspace_guard)
    runtime.register_resource_guard("target_member", _target_member_guard)


def configure_permission_runtime() -> str:
    """装配权限运行时；返回 Provider 类型。重复调用幂等。"""

    provider = DatabaseGrantsProvider()

    runtime.configure(
        get_db=get_async_db,
        get_current_user=get_current_user,
        workspace_member_model=WorkspaceMember,
        workspace_role=WorkspaceRole,
        logger=logger,
        service="identity-service",
        grants_provider=provider,
    )
    configure_provider(provider)
    _register_guards()
    logger.info("权限装配完成：identity-service provider=%s", provider.kind)
    return provider.kind


def bootstrap_permission_catalog() -> None:
    """建表 + 幂等播种（本服务是单一 owner，在 lifespan 同步引擎就绪后调用）。

    - 建表：create_all 只补缺失的六表，不动 alembic_version；已部署企业库全部跳过。
    - 播种：按包内 base.json 幂等 upsert；已有授权行不覆盖（企业运营配置保留）。
    失败直接抛出拒绝启动，不留到线上变成笼统 403。
    """

    from mem_permission.model import Base as PermissionBase
    from mem_permission.seed import init_permission_catalog

    from src import db as idb

    if idb.sync_engine is None:
        raise RuntimeError("bootstrap_permission_catalog 必须在 db.init_sync_db() 之后调用")
    PermissionBase.metadata.create_all(idb.sync_engine)
    with idb.get_db_context() as session:
        init_permission_catalog(session)


def validate_route_declarations(app, db: Session | None = None) -> list[str]:
    """启动对账：受控前缀漏挂 + 声明与目录对不上 + 守卫未注册。"""

    collect_declarations(app, service="identity-service")
    problems = find_unregistered_routes(app, CONTROLLED_PREFIXES)
    problems.extend(validate_declarations(db))

    from mem_permission.enforcement import PERMISSION_DECLARATIONS

    for item in PERMISSION_DECLARATIONS:
        name = item.get("resource_guard", "none")
        if name != "none" and runtime.resource_guard(name) is None:
            problems.append(
                f"{item['method']} {item['path']}：资源守卫未注册 {name}"
            )
    return problems


# 历史别名：调用方与测试用 require_ 前缀引用同一个工厂。
require_target_member_action = target_member_action


__all__ = [
    "CONTROLLED_PREFIXES",
    "require_target_member_action",
    "api_key_guard",
    "bootstrap_permission_catalog",
    "configure_permission_runtime",
    "current_workspace_member_guard",
    "require_tenant_admin",
    "target_member_action",
    "target_user_guard",
    "target_workspace_guard",
    "validate_route_declarations",
]
