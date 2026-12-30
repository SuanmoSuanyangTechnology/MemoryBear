"""目录装载：菜单 / 页签 / 按钮的唯一权威。

本包只带一份数据：``catalog/base.json``，内容是租户段的全部菜单、分组与三档
预设角色。它不含任何平台菜单——平台目录属于企业侧资产，不进开源包。

企业侧另外提供一份**覆盖层**（平台分组 + 平台菜单 + 版本开关），放在企业自己的
服务目录下（`premium/platform_admin/catalog/`、`ops-service/src/platform_admin/catalog/`），
通过 ``runtime.configure(catalog_overlay_path=...)`` 告诉本包去哪读。包本身不认识
「企业」这个概念，也不内置任何平台菜单。

``load_catalog()`` 返回合并后的有效目录：

    base.json 提供 menu_groups(租户) / tenant_menus / role_presets
    overlay   追加 menu_groups(平台) / platform_menus，并覆盖版本开关

覆盖层不得重复声明租户段（`tenant_menus` / `role_presets`），否则两处会漂移；
编码级重复同样直接拒绝。
"""

from __future__ import annotations

import json
from functools import lru_cache
from pathlib import Path
from typing import Any, Dict, List, Optional

from .runtime import catalog_overlay_path as _configured_overlay_path

CATALOG_DIR = Path(__file__).with_name("catalog")
BASE_CATALOG_PATH = CATALOG_DIR / "base.json"

_LIST_KEYS = ("menu_groups",)
_SWITCH_KEYS = ("removed_tabs", "active_actions", "inactive_actions", "removed_actions")


def _read(path: Path) -> Dict[str, Any]:
    with path.open(encoding="utf-8") as fh:
        return json.load(fh)


def _merge(base: Dict[str, Any], overlay: Dict[str, Any]) -> Dict[str, Any]:
    for key in ("tenant_menus", "role_presets"):
        if key in overlay:
            raise ValueError(
                f"企业覆盖层不得声明 {key}：租户段统一由 base.json 提供，两处都写会漂移"
            )

    merged: Dict[str, Any] = {
        "schema_version": base.get("schema_version", 1),
        "description": base.get("description", ""),
        "menu_groups": list(base.get("menu_groups") or []),
        "platform_menus": list(overlay.get("platform_menus") or []),
        "tenant_menus": list(base.get("tenant_menus") or []),
        "role_presets": dict(base.get("role_presets") or {}),
    }
    merged["menu_groups"].extend(overlay.get("menu_groups") or [])
    for key in _SWITCH_KEYS:
        if key in overlay:
            merged[key] = list(overlay.get(key) or [])
    return merged


def _validate(data: Dict[str, Any]) -> None:
    """结构自检：菜单编码唯一、页签编码唯一、预设引用的页签存在。"""

    menus = list(data.get("platform_menus") or []) + list(data.get("tenant_menus") or [])
    codes = [menu.get("code") for menu in menus]
    duplicated = {code for code in codes if codes.count(code) > 1}
    if duplicated:
        raise ValueError(f"菜单编码重复: {sorted(duplicated)}")

    tabs_by_menu: Dict[str, set] = {}
    for menu in menus:
        codes_in_menu = [tab.get("code") for tab in menu.get("tabs") or []]
        if len(codes_in_menu) != len(set(codes_in_menu)):
            raise ValueError(f"{menu['code']} 的页签编码重复")
        tabs_by_menu[menu["code"]] = set(codes_in_menu)

    for menu in data.get("platform_menus") or []:
        if menu.get("scope") != "platform":
            raise ValueError(
                f"平台段出现非平台菜单: {menu.get('code')}（scope={menu.get('scope')}）"
            )

    menu_codes = set(codes)
    for role_key, intent in (data.get("role_presets") or {}).items():
        for key in intent:
            if ":" not in key:
                if key not in menu_codes:
                    raise ValueError(f"预设 {role_key} 引用了不存在的菜单: {key}")
                continue
            menu_code, tab_code = key.split(":", 1)
            if menu_code not in menu_codes:
                raise ValueError(f"预设 {role_key} 引用了不存在的菜单: {menu_code}")
            if tab_code not in tabs_by_menu[menu_code]:
                raise ValueError(f"预设 {role_key} 引用了不存在的页签: {key}")

    group_keys = [
        (group.get("scope"), group.get("space_level") or "", group.get("name"))
        for group in data.get("menu_groups") or []
    ]
    duplicated_groups = {key for key in group_keys if group_keys.count(key) > 1}
    if duplicated_groups:
        raise ValueError(f"菜单分组重复: {sorted(duplicated_groups)}")


@lru_cache(maxsize=4)
def _load_effective(overlay: Optional[str]) -> Dict[str, Any]:
    base = _read(BASE_CATALOG_PATH)
    merged = _merge(base, _read(Path(overlay))) if overlay else _merge(base, {})
    _validate(merged)
    return merged


def load_catalog(overlay: Optional[str] = None) -> Dict[str, Any]:
    """合并后的有效目录。

    不传 overlay 时用宿主 ``runtime.configure(catalog_overlay_path=...)`` 登记的
    企业目录；社区版不登记，拿到的就是纯 base.json。
    """

    path = overlay or _configured_overlay_path()
    return _load_effective(str(path) if path else None)


def load_base_catalog() -> Dict[str, Any]:
    """只读 base.json：社区版下发菜单用，不含平台段。"""

    return _load_effective(None)


def reload_catalog() -> None:
    _load_effective.cache_clear()


__all__ = [
    "BASE_CATALOG_PATH",
    "CATALOG_DIR",
    "load_base_catalog",
    "load_catalog",
    "reload_catalog",
]