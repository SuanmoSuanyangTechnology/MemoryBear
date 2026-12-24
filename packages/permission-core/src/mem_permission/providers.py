"""授权来源协议 + 唯一的数据库实现（两版共用）。

一次判定需要两样东西——目标菜单的目录信息、某角色的已授权键集合。
`DatabaseGrantsProvider` 查包内 ORM 映射的六张表；两版差异只在播种输入
（社区 identity 按 base.json 播种，企业宿主播种完整目录），运行时同一条路径。
`PresetGrantsProvider` 仅供无库单元测试与预设展开校验，不再是部署形态。

产出同样的三个键集合，判定顺序、拒绝语义、前端消费口径完全一致：

- ``menus``   菜单编码
- ``tabs``    ``menu_code:tab_code``
- ``actions`` ``menu_code:tab_code:action_code``（菜单直挂按钮的 tab 段为空）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, FrozenSet, Optional, Protocol, Set, runtime_checkable

from . import catalog as catalog_module
from .constants import ROLE_SCOPE_PLATFORM
from .presets import PresetGrants, action_key, expand_intent, tab_key


@dataclass(frozen=True)
class MenuTarget:
    """一次判定对应的目录节点；不可用（停用/废弃）时 ``usable=False``。

    ``tabs`` / ``actions`` 是**当前可用**集合（过滤停用与废弃），供运行时鉴权；
    ``registered_tabs`` / ``registered_actions`` 是**已登记且未废弃**集合（含停用），
    供启动对账——版本开关（inactive_actions）只是关闸，不删挂载点，
    挂在停用按钮上的声明不应阻断启动。缺省（None）回退到可用集合。
    """

    code: str
    scope: str
    usable: bool
    tabs: FrozenSet[str] = frozenset()
    actions: FrozenSet[tuple] = frozenset()
    registered_tabs: Optional[FrozenSet[str]] = None
    registered_actions: Optional[FrozenSet[tuple]] = None

    @property
    def binding_tabs(self) -> FrozenSet[str]:
        """启动对账口径：已登记即合法，停用不算未登记。"""
        return self.tabs if self.registered_tabs is None else self.registered_tabs

    @property
    def binding_actions(self) -> FrozenSet[tuple]:
        return self.actions if self.registered_actions is None else self.registered_actions


@dataclass
class Grants:
    """某角色的已授权键集合。"""

    menus: Set[str] = field(default_factory=set)
    tabs: Set[str] = field(default_factory=set)
    actions: Set[str] = field(default_factory=set)

    def has_menu(self, menu_code: str) -> bool:
        return menu_code in self.menus

    def has_tab(self, menu_code: str, tab_code: str) -> bool:
        return tab_key(menu_code, tab_code) in self.tabs

    def has_action(self, menu_code: str, tab_code: Optional[str], action_code: str) -> bool:
        return action_key(menu_code, tab_code, action_code) in self.actions


@runtime_checkable
class GrantsProvider(Protocol):
    """调用方必须提供的两件事。``db`` 由宿主依赖注入，社区实现忽略它。"""

    def resolve_target(self, db: Any, menu_code: str) -> Optional[MenuTarget]:
        ...

    def load(self, db: Any, role_scope: str, role_key: str) -> Grants:
        ...


class PresetGrantsProvider:
    """社区：目录与授权都读 base.json，不需要数据库。"""

    kind = "preset"

    def __init__(self, overlay: Optional[str] = None, catalog: Optional[Dict[str, Any]] = None):
        self._overlay = overlay
        self._catalog = catalog

    def _data(self) -> Dict[str, Any]:
        if self._catalog is not None:
            return self._catalog
        return catalog_module.load_catalog(self._overlay)

    def resolve_target(self, db: Any, menu_code: str) -> Optional[MenuTarget]:
        data = self._data()
        for menu in list(data.get("tenant_menus") or []) + list(
            data.get("platform_menus") or []
        ):
            if menu.get("code") != menu_code:
                continue
            tabs = frozenset(
                tab["code"]
                for tab in menu.get("tabs") or []
                if tab.get("code") and tab.get("is_active", True) and not tab.get("is_deprecated")
            )
            actions = {(None, action[0]) for action in menu.get("actions") or []}
            for tab in menu.get("tabs") or []:
                for action in tab.get("actions") or []:
                    actions.add((tab["code"], action[0]))
            # 页签不可用时仅过滤运行时按钮，保留目录登记用于对账。
            registered_tabs = frozenset(
                tab["code"] for tab in menu.get("tabs") or [] if tab.get("code")
            )
            return MenuTarget(
                code=menu_code,
                scope=menu.get("scope") or "tenant",
                usable=bool(menu.get("is_active", True))
                and not bool(menu.get("is_deprecated", False)),
                tabs=tabs,
                actions=frozenset((tab, code) for tab, code in actions if not tab or tab in tabs),
                registered_tabs=registered_tabs,
                registered_actions=frozenset(actions),
            )
        return None

    def load(self, db: Any, role_scope: str, role_key: str) -> Grants:
        if role_scope == ROLE_SCOPE_PLATFORM:
            # 社区版没有平台菜单，也没有平台角色授权。
            return Grants()
        data = self._data()
        preset: PresetGrants = expand_intent(data, role_key)
        disabled = {
            tab_key(menu['code'], tab['code'])
            for menu in data.get('tenant_menus') or [] for tab in menu.get('tabs') or []
            if tab.get('code') and (not tab.get('is_active', True) or tab.get('is_deprecated'))
        }
        return Grants(
            menus=set(preset.menus), tabs=set(preset.tabs) - disabled,
            actions={key for key in preset.actions if key.rsplit(':', 1)[0] not in disabled},
        )


class DatabaseGrantsProvider:
    """两版唯一运行时授权来源：目录与授权都读六张权限表。

    平台管理员按可用平台目录读时计算全量（与 grants.load_effective_permissions
    同口径），不依赖首播留下的授权行；其余角色读已保存授权，停用/废弃节点失效。
    """

    kind = "database"

    def resolve_target(self, db: Any, menu_code: str) -> Optional[MenuTarget]:
        from .model import PermissionMenu

        menu = db.query(PermissionMenu).filter(PermissionMenu.code == menu_code).first()
        return self._menu_target(menu)

    async def resolve_target_async(self, db, menu_code: str) -> Optional[MenuTarget]:
        from sqlalchemy import select
        from sqlalchemy.orm import selectinload
        from .model import PermissionMenu

        menu = await db.scalar(select(PermissionMenu).where(PermissionMenu.code == menu_code)
                               .options(selectinload(PermissionMenu.actions)))
        return self._menu_target(menu)

    @staticmethod
    def _menu_target(menu) -> Optional[MenuTarget]:
        if menu is None:
            return None
        tabs = frozenset(
            tab.get("code")
            for tab in (menu.tabs or [])
            if isinstance(tab, dict) and tab.get("code") and tab.get("is_active", True)
            and not tab.get("is_deprecated")
        )
        actions = frozenset(
            (action.tab_code, action.code)
            for action in (menu.actions or [])
            if action.is_active and not action.is_deprecated
            and (not action.tab_code or action.tab_code in tabs)
        )
        # 对账口径：已登记且未废弃即合法，停用（版本开关）不算未登记。
        registered_tabs = frozenset(
            tab.get("code")
            for tab in (menu.tabs or [])
            if isinstance(tab, dict) and tab.get("code")
        )
        registered_actions = frozenset(
            (action.tab_code, action.code)
            for action in (menu.actions or [])
            if not action.is_deprecated
        )
        return MenuTarget(
            code=menu.code,
            scope=menu.scope,
            usable=bool(menu.is_active) and not bool(menu.is_deprecated),
            tabs=tabs,
            actions=actions,
            registered_tabs=registered_tabs,
            registered_actions=registered_actions,
        )

    async def load_async(self, db, role_scope: str, role_key: str) -> Grants:
        from sqlalchemy import select
        from .grants import load_role_grants_async
        from .model import PermissionAction, PermissionMenu

        grants = await load_role_grants_async(db, role_scope, role_key)
        if not grants.menu_ids:
            return Grants()
        menus = (await db.execute(select(
            PermissionMenu.id, PermissionMenu.code, PermissionMenu.tabs,
        ).where(PermissionMenu.id.in_(grants.menu_ids), PermissionMenu.is_active.is_(True),
                PermissionMenu.is_deprecated.is_(False)))).all()
        codes = {mid: code for mid, code, _ in menus}
        disabled = {
            tab_key(code, tab['code']) for _, code, tabs in menus for tab in tabs or []
            if isinstance(tab, dict) and tab.get('code')
            and (not tab.get('is_active', True) or tab.get('is_deprecated'))
        }
        names = set(codes.values())
        tabs = {key for key in grants.tab_keys if key.split(':', 1)[0] in names and key not in disabled}
        actions = set()
        if grants.action_ids and codes:
            rows = await db.execute(select(
                PermissionAction.menu_id, PermissionAction.tab_code, PermissionAction.code,
            ).where(PermissionAction.id.in_(grants.action_ids), PermissionAction.menu_id.in_(codes.keys()),
                    PermissionAction.is_active.is_(True), PermissionAction.is_deprecated.is_(False)))
            actions = {action_key(codes[mid], tab, code) for mid, tab, code in rows
                       if not tab or tab_key(codes[mid], tab) not in disabled}
        return Grants(menus=names, tabs=tabs, actions=actions)

    def load(self, db: Any, role_scope: str, role_key: str) -> Grants:
        from .grants import load_effective_permissions
        from .model import PermissionAction, PermissionMenu

        effective = load_effective_permissions(db, role_scope, role_key)
        usable = set(effective.usable_menu_ids) & set(effective.menu_ids)
        codes = {
            row[0]
            for row in db.query(PermissionMenu.code)
            .filter(PermissionMenu.id.in_(list(usable) or [None]))
            .all()
        }
        actions: Set[str] = set()
        if effective.action_ids:
            rows = (
                db.query(PermissionMenu.code, PermissionAction.tab_code, PermissionAction.code)
                .join(PermissionAction, PermissionAction.menu_id == PermissionMenu.id)
                .filter(PermissionAction.id.in_(list(effective.action_ids)))
                .all()
            )
            actions = {f"{menu_code}:{tab_code or ''}:{code}" for menu_code, tab_code, code in rows}
        return Grants(menus=codes, tabs=set(effective.tab_keys), actions=actions)


_PROVIDER: Optional[GrantsProvider] = None


def configure_provider(provider: GrantsProvider) -> None:
    """装配期指定授权来源；运行期不允许再换。"""

    global _PROVIDER
    _PROVIDER = provider


def get_provider() -> GrantsProvider:
    if _PROVIDER is None:
        raise RuntimeError(
            "权限 Provider 未装配：宿主在导入路由前调用 "
            "providers.configure_provider(DatabaseGrantsProvider())"
        )
    return _PROVIDER


def reset_provider() -> None:
    global _PROVIDER
    _PROVIDER = None


__all__ = [
    "DatabaseGrantsProvider",
    "Grants",
    "GrantsProvider",
    "MenuTarget",
    "PresetGrantsProvider",
    "configure_provider",
    "get_provider",
    "reset_provider",
]