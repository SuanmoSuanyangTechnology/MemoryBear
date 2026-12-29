"""权限部署装配：把本服务的宿主实现交给公共包。

本服务的身份是网关注入头解析出的 `Principal`（actor_id / tenant_id /
workspace_id），没有 `is_superuser`、没有 `current_workspace_id`。公共包的
`resolve_tenant_role` 需要这两项，所以这里按 actor_id 读现有 `users` 表投影成
角色推导输入——不新建表、不改模型，`cross_domain_read.users` 已有这两列。

单一数据库路径：两版都用包内 DatabaseGrantsProvider 查六表；建表与播种由
identity-service 单一 owner 负责，本服务只读，不建表不播种。

必须在导入任何路由模块之前调用 `configure_permission_runtime()`。
"""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Annotated, Any
from uuid import UUID

from fastapi import Depends, HTTPException, Request, status
from mem_permission import runtime
from mem_permission.enforcement import (
    collect_declarations,
    find_unregistered_routes,
    require_tenant_read,
    validate_declarations,
)
from mem_permission.providers import DatabaseGrantsProvider, configure_provider
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .api.dependencies import Principal, get_principal
from .models.app_model import App
from .models.workspace_model import WorkspaceMember, WorkspaceRole
from .repositories import cross_domain_read

logger = logging.getLogger(__name__)

# 受控前缀：控制台定义面（/api，用户 JWT，受角色菜单权限管控）。
# 运行时对话、公开分享、webhook、operator 面不在此列——它们各有自己的凭据契约。
# `/internal/v1/assets` 是 v1（API Key）专属别名面，走 API Key scopes，不在此列。
CONTROLLED_PREFIXES: tuple[str, ...] = (
    "/internal/v1/apps",
    "/internal/v1/tools",
    "/internal/v1/skills",
    "/internal/v1/annotations",
    "/internal/v1/prompt-optimizer",
)


@dataclass(frozen=True)
class PermissionUser:
    """角色推导所需的最小用户投影；来源是库里的 users 行，不是调用方头。"""

    id: UUID
    tenant_id: UUID | None
    is_superuser: bool
    is_active: bool
    current_workspace_id: UUID | None
    username: str | None = None


def _permission_user_from_row(row: Any, principal: Principal) -> PermissionUser:
    """把 users 行 + 请求上下文合成投影。

    `current_workspace_id` 取本次请求的工作空间（网关已解析并校验），不是 users
    表里那个「上次停留的空间」——同一个人可以在多个空间间切换，按库里的旧值判
    角色会判到别的空间去。
    """

    return PermissionUser(
        id=row.id,
        tenant_id=getattr(row, "tenant_id", None),
        is_superuser=bool(getattr(row, "is_superuser", False)),
        is_active=bool(getattr(row, "is_active", True)),
        current_workspace_id=principal.workspace_id,
        username=getattr(row, "username", None),
    )


async def get_permission_db(request: Request) -> AsyncIterator[AsyncSession]:
    # 独立于业务事务，复用进程内异步引擎。
    async with request.app.state.runtime.database.async_session() as session:
        yield session


PermissionDb = Annotated[AsyncSession, Depends(get_permission_db)]


async def get_permission_user(
    db: PermissionDb,
    principal: Principal = Depends(get_principal),
) -> PermissionUser:
    """公共包的身份依赖：按 actor_id 读真实用户行，读不到即 401。"""

    users = cross_domain_read.users
    row = (await db.execute(select(users).where(users.c.id == principal.actor_id))).first()
    if row is None or not row.is_active:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Could not validate credentials",
            headers={"WWW-Authenticate": "Bearer"},
        )
    return _permission_user_from_row(row, principal)





# ─── 对象级守卫 ─────────────────────────────────────────────────────────
#
# 菜单/页签/按钮只回答「能不能做这类操作」；守卫回答「这个应用是不是你的」。
# 共享进来的应用可读不可写：写守卫只认 app.workspace_id == 当前空间。


def _denied(detail: str = "无权访问该资源") -> HTTPException:
    return HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)


async def _app_of(request: Request, user: PermissionUser, db: AsyncSession) -> App | None:
    app_id = request.path_params.get("app_id")
    if app_id is None or user.tenant_id is None or user.current_workspace_id is None:
        return None
    try:
        app_uuid = UUID(str(app_id))
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="应用不存在") from exc
    workspaces = cross_domain_read.workspaces
    return await db.scalar(
        select(App)
        .join(workspaces, workspaces.c.id == App.workspace_id)
        .where(
            App.id == app_uuid,
            App.is_active.is_(True),
            workspaces.c.is_active.is_(True),
            workspaces.c.tenant_id == user.tenant_id,
        )
    )


async def application_read_guard(
    request: Request, user: PermissionUser, db: AsyncSession, *, shared_only: bool = False
) -> bool:
    """本空间自有应用可读；共享进来的应用交给业务层的共享判定。"""

    app = await _app_of(request, user, db)
    if app is None:
        raise _denied()
    if app.workspace_id == user.current_workspace_id:
        if shared_only:
            raise _denied()
        return True
    from .services.asset_release_resolver import AsyncAssetReleaseResolver

    if await AsyncAssetReleaseResolver(db).can_access(
        app_id=app.id, workspace_id=user.current_workspace_id, reference_tenant_id=user.tenant_id
    ):
        return True
    raise _denied()


def config_read_permission():
    """编排可读；仅命中 Agent 菜单时，只允许共享到当前空间的应用。"""
    check = require_tenant_read(
        ("business.application", "orchestration", None),
        ("business.application", None, None),
    )

    async def authorize(
        request: Request,
        db: PermissionDb,
        user: PermissionUser = Depends(get_permission_user),
        matched: tuple = Depends(check),
    ):
        try:
            return await application_read_guard(request, user, db, shared_only=matched[1] is None)
        finally:
            await db.rollback()

    return authorize


async def application_write_guard(request: Request, user: PermissionUser, db: AsyncSession) -> bool:
    """只有本空间自有的应用可写；共享引用一律不可写。"""

    app = await _app_of(request, user, db)
    if app is None or app.workspace_id != user.current_workspace_id:
        raise _denied()
    return True


async def workspace_member_guard(request: Request, user: PermissionUser, db: AsyncSession) -> bool:
    """无 app_id 的写接口（创建/导入）：调用者必须是当前空间有效成员。"""

    workspace_id = user.current_workspace_id
    if workspace_id is None:
        raise _denied("未选择工作空间")
    if user.is_superuser:
        workspaces = cross_domain_read.workspaces
        workspace = (await db.execute(select(workspaces.c.tenant_id).where(
            workspaces.c.id == workspace_id
        ))).first()
        return workspace is not None and workspace.tenant_id == user.tenant_id
    members = cross_domain_read.workspace_members.c
    member_id = await db.scalar(select(members.id).where(
        members.user_id == user.id, members.workspace_id == workspace_id,
        members.is_active.is_(True),
    ).limit(1))
    if member_id is None:
        raise _denied()
    return True


def _register_guards() -> None:
    # FastAPI 请求依赖可能在流式响应结束后才回收，守卫返回前先释放读连接。
    def short_read(guard):
        async def check(request, user, db):
            try:
                return await guard(request, user, db)
            finally:
                await db.rollback()
        return check

    async def resource_center_read(request, user, db):
        # 租户页签不依赖当前空间；Key 仍须校验创建者的绑定空间权限。
        if getattr(request.state, "is_api_key", False) is True:
            return await workspace_member_guard(request, user, db)
        return True

    runtime.register_resource_guard("resource_center_read", short_read(resource_center_read))
    runtime.register_resource_guard("application", short_read(application_read_guard))
    runtime.register_resource_guard("application_write", short_read(application_write_guard))
    runtime.register_resource_guard("workspace_member", short_read(workspace_member_guard))


def configure_permission_runtime(settings: Any | None = None) -> str:
    """装配权限运行时；返回 Provider 类型。重复调用幂等。

    单一数据库路径：两版都用包内 DatabaseGrantsProvider 查六表；
    建表与播种由 identity-service 单一 owner 负责，本服务只读。
    settings 参数保留签名兼容，权限模块不再读部署形态。
    """

    provider = DatabaseGrantsProvider()

    runtime.configure(
        get_db=get_permission_db,
        get_current_user=get_permission_user,
        workspace_member_model=WorkspaceMember,
        workspace_role=WorkspaceRole,
        logger=logger,
        service="application-service",
        grants_provider=provider,
    )
    configure_provider(provider)
    _register_guards()
    logger.info(
        "权限装配完成：application-service provider=%s", provider.kind
    )
    return provider.kind


def _validate_permission_routes(app, database: Any) -> list[str]:
    """启动对账：受控前缀漏挂 + 声明与库目录对不上 + 守卫未注册。

    两版同样借一个 Session 读目录（identity 已播种）；database=None 仅限
    无库单测，此时目录解析不了会如实报问题。
    """

    collect_declarations(app, service="application-service")
    problems = find_unregistered_routes(app, CONTROLLED_PREFIXES)

    if database is not None:
        with database.sync_session() as db:
            problems.extend(validate_declarations(db))
    else:
        problems.extend(validate_declarations(None))

    from mem_permission.enforcement import PERMISSION_DECLARATIONS

    for item in PERMISSION_DECLARATIONS:
        name = item.get("resource_guard", "none")
        if name != "none" and runtime.resource_guard(name) is None:
            problems.append(f"{item['method']} {item['path']}：资源守卫未注册 {name}")
    return problems


__all__ = [
    "CONTROLLED_PREFIXES",
    "PermissionUser",
    "application_read_guard",
    "application_write_guard",
    "configure_permission_runtime",
    "get_permission_user",
    "workspace_member_guard",
]
