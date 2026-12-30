"""三档租户预设角色的授权展开（社区版唯一授权来源）。

`base.json` 的 `role_presets` 用四种写法表达授权意图：

- ``null``         不授予该菜单
- ``""``           只授予菜单本身（只读落点）
- ``"all"``        菜单 + 全部页签 + 全部按钮
- ``["a","b"]``    菜单 + 这些按钮（页签按需补齐）

键写法：``menu_code`` 表示菜单，``menu_code:tab_code`` 表示页签。
展开结果与数据库授权同样归一到三个集合，判定代码两边共用：

- ``menus``   菜单编码
- ``tabs``    ``menu_code:tab_code``
- ``actions`` ``menu_code:tab_code:action_code``（菜单直挂按钮的 tab 段为空）
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, Iterable, List, Set

from .constants import TENANT_ROLE_PRESETS


@dataclass
class PresetGrants:
    menus: Set[str] = field(default_factory=set)
    tabs: Set[str] = field(default_factory=set)
    actions: Set[str] = field(default_factory=set)

    def is_empty(self) -> bool:
        return not (self.menus or self.tabs or self.actions)


def action_key(menu_code: str, tab_code: str | None, action_code: str) -> str:
    return f"{menu_code}:{tab_code or ''}:{action_code}"


def tab_key(menu_code: str, tab_code: str) -> str:
    return f"{menu_code}:{tab_code}"


def _menu_actions(menu: Dict[str, Any]) -> List[str]:
    return [action[0] for action in (menu.get("actions") or [])]


def _tab_actions(tab: Dict[str, Any]) -> List[str]:
    return [action[0] for action in (tab.get("actions") or [])]


def expand_intent(catalog: Dict[str, Any], role_key: str) -> PresetGrants:
    """把一个角色的预设意图展开成三个键集合；未知角色返回空集。"""

    intent = (catalog.get("role_presets") or {}).get(role_key)
    grants = PresetGrants()
    if not intent:
        return grants

    menus_by_code = {
        menu["code"]: menu
        for menu in list(catalog.get("tenant_menus") or [])
        + list(catalog.get("platform_menus") or [])
    }

    for key, value in intent.items():
        if value is None:
            continue

        if ":" in key:
            menu_code, tab_code = key.split(":", 1)
            menu = menus_by_code.get(menu_code)
            if menu is None:
                continue
            tab = next(
                (item for item in menu.get("tabs") or [] if item.get("code") == tab_code),
                None,
            )
            if tab is None:
                continue
            grants.menus.add(menu_code)
            grants.tabs.add(tab_key(menu_code, tab_code))
            if value == "all":
                grants.actions.update(
                    action_key(menu_code, tab_code, code) for code in _tab_actions(tab)
                )
            elif isinstance(value, list):
                wanted = set(value)
                grants.actions.update(
                    action_key(menu_code, tab_code, code)
                    for code in _tab_actions(tab)
                    if code in wanted
                )
            continue

        menu = menus_by_code.get(key)
        if menu is None:
            continue
        grants.menus.add(key)
        if value == "all":
            grants.tabs.update(
                tab_key(key, tab["code"]) for tab in menu.get("tabs") or []
            )
            grants.actions.update(
                action_key(key, None, code) for code in _menu_actions(menu)
            )
            for tab in menu.get("tabs") or []:
                grants.actions.update(
                    action_key(key, tab["code"], code) for code in _tab_actions(tab)
                )
        elif isinstance(value, list):
            wanted = set(value)
            grants.actions.update(
                action_key(key, None, code)
                for code in _menu_actions(menu)
                if code in wanted
            )
    return grants


def resolve_role_grants(
    catalog: Dict[str, Any], role_key: str | None
) -> PresetGrants:
    """按角色取展开结果；角色为空时返回空集（等于无权限）。"""

    if not role_key:
        return PresetGrants()
    return expand_intent(catalog, role_key)


def known_roles() -> tuple[str, ...]:
    return TENANT_ROLE_PRESETS


def iter_menu_codes(catalog: Dict[str, Any]) -> Iterable[str]:
    for menu in catalog.get("tenant_menus") or []:
        yield menu["code"]


__all__ = [
    "PresetGrants",
    "action_key",
    "expand_intent",
    "iter_menu_codes",
    "known_roles",
    "resolve_role_grants",
    "tab_key",
]