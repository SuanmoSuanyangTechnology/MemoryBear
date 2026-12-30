"""社区版、企业版共用的侧栏查询和权限投影。宿主负责解析角色和加载授权。"""
from __future__ import annotations

from sqlalchemy.orm import Session

from .constants import SCOPE_PLATFORM, SPACE_INSIDE, TENANT_MENU_SCOPES
from .grants import EffectivePermissions
from .model import PermissionAction, PermissionMenu, PermissionMenuGroup
from .providers import Grants


def assemble_sidebar_payload(
    db: Session,
    role_key: str | None,
    grants: Grants | EffectivePermissions | None,
    *,
    platform: bool = False,
    include_inside: bool = True,
) -> dict:
    """按宿主传入的编码授权或 ID 授权查询，扁平权限直接取自菜单投影。"""
    if grants is None:
        return {'role': role_key, 'groups': [], 'permissions': {'menus': [], 'tabs': [], 'actions': []}}
    scopes = (SCOPE_PLATFORM,) if platform else TENANT_MENU_SCOPES
    menus = db.query(PermissionMenu).filter(
        PermissionMenu.scope.in_(scopes),
        PermissionMenu.is_active.is_(True),
        PermissionMenu.is_deprecated.is_(False),
    ).order_by(PermissionMenu.sort, PermissionMenu.name).all()
    groups = db.query(PermissionMenuGroup).filter(
        PermissionMenuGroup.scope.in_(scopes)
    ).order_by(PermissionMenuGroup.sort, PermissionMenuGroup.name).all()

    by_code = isinstance(grants, Grants)
    visible = {}
    by_group = {}
    menu_keys, tab_keys, action_keys = set(), set(), set()
    for menu in menus:
        if not include_inside and menu.space_level == SPACE_INSIDE:
            continue
        personal = not platform and menu.is_personal
        # identity 过滤隐藏入口；管理端宿主的个人固定入口不受隐藏开关影响。
        if menu.is_hidden and (by_code or not personal):
            continue
        if not personal:
            if not grants.has_menu(menu.code if by_code else menu.id):
                continue
            menu_keys.add(menu.code)
        tabs = []
        for tab in menu.tabs or []:
            if not isinstance(tab, dict) or not tab.get('code'):
                continue
            if not tab.get('is_active', True) or tab.get('is_deprecated'):
                continue
            key = f"{menu.code}:{tab['code']}"
            if key in (grants.tabs if by_code else grants.tab_keys):
                tabs.append({'code': tab['code'], 'name': tab.get('name')})
                tab_keys.add(key)
        item = {
            'code': menu.code, 'name': menu.name, 'name_en': menu.name_en,
            'space_level': menu.space_level, 'path': menu.path, 'icon': menu.icon,
            'active_icon': menu.active_icon, 'sort': menu.sort or 0,
            'tabs': tabs, 'actions': [],
        }
        visible[menu.id] = item
        by_group.setdefault(menu.group_id, []).append(item)

    if visible:
        actions = db.query(PermissionAction).filter(
            PermissionAction.menu_id.in_(list(visible)),
            PermissionAction.is_active.is_(True),
            PermissionAction.is_deprecated.is_(False),
        ).order_by(PermissionAction.sort).all()
        for action in actions:
            item = visible[action.menu_id]
            code = item['code']
            if action.tab_code and f'{code}:{action.tab_code}' not in tab_keys:
                continue
            allowed = (grants.has_action(code, action.tab_code, action.code)
                       if by_code else grants.has_action(action.id))
            if not allowed:
                continue
            local = f'{action.tab_code}:{action.code}' if action.tab_code else action.code
            item['actions'].append(local)
            action_keys.add(f'{code}:{local}')

    result = [
        {'name': group.name, 'name_en': group.name_en, 'space_level': group.space_level,
         'sort': group.sort or 0, 'menus': by_group[group.id]}
        for group in groups if group.id in by_group
    ]
    if None in by_group:
        result.append({'name': None, 'name_en': None, 'sort': 0, 'menus': by_group[None]})
    return {
        'role': role_key, 'groups': result,
        'permissions': {'menus': sorted(menu_keys), 'tabs': sorted(tab_keys),
                        'actions': sorted(action_keys)},
    }
