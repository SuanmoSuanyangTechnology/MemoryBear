"""租户菜单下发（GET /api/menus，两版恒注册）。

数据源于库内目录与授权：本服务启动时按包内 base.json 幂等播种（企业部署
由 premium/ops 播种完整目录），运行时用包内 DatabaseGrantsProvider 读六表，
与路由判定同一份授权。菜单返回组装由 permission-core 提供，两版共用。
"""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from mem_permission.constants import ROLE_SCOPE_TENANT, TENANT_MENU_SCOPES
from mem_permission.enforcement import exempt, resolve_tenant_role_async
from mem_permission.model import PermissionAction, PermissionMenu, PermissionMenuGroup
from mem_permission.providers import Grants, get_provider

from src.core.deps import get_permission_user
from src.core.response_utils import success
from src.db import get_async_db
from src.i18n import get_translator
from src.models.user_model import User
from src.schemas.response_schema import ApiResponse

router = APIRouter(prefix="/menus", tags=["Tenant - Menus"])

_EMPTY = Grants()


async def build_tenant_menus(db: AsyncSession, user: User) -> dict:
    """按当前账号算出侧边栏与扁平权限集合（与路由判定同源读库）。"""

    workspace_id = getattr(user, "current_workspace_id", None)
    role_key = None
    if workspace_id or getattr(user, "is_superuser", False):
        role_key = await resolve_tenant_role_async(db, user)
    grants = await get_provider().load_async(db, ROLE_SCOPE_TENANT, role_key) if role_key else _EMPTY

    menus = (await db.scalars(select(PermissionMenu).where(
        PermissionMenu.scope.in_(TENANT_MENU_SCOPES),
        PermissionMenu.is_active.is_(True), PermissionMenu.is_deprecated.is_(False),
    ).order_by(PermissionMenu.sort, PermissionMenu.name))).all()
    visible, by_group = {}, {}
    menu_keys, tab_keys, action_keys = set(), set(), set()
    for menu in menus:
        if menu.is_hidden or (workspace_id is None and menu.space_level == 'inside'):
            continue
        if not menu.is_personal:
            if not grants.has_menu(menu.code):
                continue
            menu_keys.add(menu.code)
        tabs = []
        for tab in menu.tabs or []:
            if not isinstance(tab, dict) or not tab.get('code'):
                continue
            key = f"{menu.code}:{tab['code']}"
            if tab.get('is_active', True) and not tab.get('is_deprecated') and key in grants.tabs:
                tabs.append({'code': tab['code'], 'name': tab.get('name')})
                tab_keys.add(key)
        item = dict(code=menu.code, name=menu.name, name_en=menu.name_en,
                    space_level=menu.space_level, path=menu.path, icon=menu.icon,
                    active_icon=menu.active_icon, sort=menu.sort or 0, tabs=tabs, actions=[])
        visible[menu.id] = item
        by_group.setdefault(menu.group_id, []).append(item)
    if visible:
        actions = await db.scalars(select(PermissionAction).where(
            PermissionAction.menu_id.in_(visible.keys()), PermissionAction.is_active.is_(True),
            PermissionAction.is_deprecated.is_(False),
        ).order_by(PermissionAction.sort))
        for action in actions:
            item = visible[action.menu_id]
            code = item['code']
            if action.tab_code and f'{code}:{action.tab_code}' not in tab_keys:
                continue
            if grants.has_action(code, action.tab_code, action.code):
                local = f'{action.tab_code}:{action.code}' if action.tab_code else action.code
                item['actions'].append(local)
                action_keys.add(f'{code}:{local}')
    groups = await db.scalars(select(PermissionMenuGroup).where(
        PermissionMenuGroup.scope.in_(TENANT_MENU_SCOPES)
    ).order_by(PermissionMenuGroup.sort, PermissionMenuGroup.name))
    result = [dict(name=g.name, name_en=g.name_en, space_level=g.space_level,
                   sort=g.sort or 0, menus=by_group[g.id]) for g in groups if g.id in by_group]
    if None in by_group:
        result.append(dict(name=None, name_en=None, sort=0, menus=by_group[None]))
    return dict(role=role_key, groups=result, permissions=dict(
        menus=sorted(menu_keys), tabs=sorted(tab_keys), actions=sorted(action_keys)))


@router.get("", response_model=ApiResponse)
@exempt("本人菜单下发：按当前账号自身角色计算，是权限的消费方；套菜单鉴权会形成自锁")
async def get_tenant_menus(
    db: AsyncSession = Depends(get_async_db),
    current_user: User = Depends(get_permission_user),
    t: Callable = Depends(get_translator),
):
    """下发当前账号的侧边栏与扁平权限集合（与路由判定同源读库）。"""

    return success(data=await build_tenant_menus(db, current_user), msg=t("common.success"))


__all__ = ["build_tenant_menus", "get_tenant_menus", "router"]
