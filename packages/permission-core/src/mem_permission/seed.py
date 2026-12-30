"""角色权限与菜单目录的幂等播种（两版共用，随 core 开源）。

播种输入是唯一版本差异：

- 社区：identity-service 启动时用包内 ``catalog/base.json``（租户段）；
- 企业：宿主用自己的完整 ``menu_catalog.json``（租户段 + 平台段 + 版本开关），
  经 ``configure(catalog_path=...)`` 或 ``init_permission_catalog(db, catalog_path=...)`` 传入。

所有播种都是幂等 upsert：按稳定键（菜单 code、菜单+页签 code、菜单+页签+按钮 code）
比对，已存在则只校正名称、排序和分组归属，不覆盖运营侧改过的启用/隐藏状态。

角色授权只在角色还没有任何授权行时才写入整份预设，避免重启把运营配置冲掉；
对已有租户管理员，仅增量补授本次首次出现的目录。

本模块在 import 期不读任何文件、不碰数据库：目录在首次调用时按路径装载并缓存。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Dict, List, Optional, Sequence, Tuple
from uuid import UUID

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from .catalog import BASE_CATALOG_PATH
from .constants import (
    ROLE_CODE_OPERATIONS_SPECIALIST,
    ROLE_CODE_PLATFORM_ADMIN,
    ROLE_SCOPE_PLATFORM,
    ROLE_SCOPE_TENANT,
    SCOPE_BUSINESS,
    SCOPE_PLATFORM,
    SCOPE_TENANT,
    SPACE_LEVELS,
    TENANT_ROLE_TENANT_ADMIN,
)
from .grants import grant_everything, load_role_grants, save_role_grants, permission_cache
from .model import (
    PermissionAction,
    PermissionMenu,
    PermissionMenuGroup,
    RolePermission,
    RolePermissionState,
)
from .runtime import lazy_logger, optional

logger = lazy_logger()


# ═══════════════════════════════════════════════════════════════════════
# 目录装载
#
# 输入 JSON 的键：
#   menu_groups     菜单分组（租户段必有；企业完整目录含平台分组）
#   platform_menus  平台端菜单（scope 固定 platform；base.json 为空）
#   tenant_menus    租户端菜单（scope 自带 business / tenant）
#   role_presets    租户三种预设角色的授权意图
#   removed_tabs / removed_actions / inactive_actions / active_actions  版本开关
#
# 结构：菜单 dict(code, name, name_en, scope, path, group, sort, flags, tabs, actions)
#   tabs    元素：dict(code, name, sort, is_active, actions)
#   actions 元素：[code, 中文名] 或 [code, 中文名, 视觉分组标题]
# ═══════════════════════════════════════════════════════════════════════


def _normalize_menus(specs: Sequence[dict]) -> List[dict]:
    """把 JSON 里的 actions 数组还原成 (code, name[, group_label]) 三元组。"""
    menus: List[dict] = []
    for spec in specs:
        menu = dict(spec)
        if "actions" in menu:
            menu["actions"] = [tuple(action) for action in (menu.get("actions") or [])]
        if menu.get("tabs"):
            tabs: List[dict] = []
            for tab in menu["tabs"]:
                item = dict(tab)
                item["actions"] = [tuple(action) for action in (item.get("actions") or [])]
                tabs.append(item)
            menu["tabs"] = tabs
        menus.append(menu)
    return menus


def _normalize_switches(entries: Sequence[Sequence[str]], label: str) -> frozenset:
    """版本开关条目统一成 (菜单编码, 页签编码或 None, 按钮编码)。

    两元组只作用于直接挂在菜单下的按钮；页签内的按钮必须写三元组
    [菜单, 页签, 按钮]，否则同名按钮（如 create/delete）会跨页签误伤。
    """
    normalized = set()
    for entry in entries or []:
        parts = tuple(entry)
        if len(parts) == 2:
            normalized.add((parts[0], None, parts[1]))
        elif len(parts) == 3:
            normalized.add((parts[0], parts[1] or None, parts[2]))
        else:
            raise ValueError(f"{label} 条目格式错误（需 2 或 3 项）: {entry}")
    return frozenset(normalized)


def _validate_catalog(
    tenant_groups: Sequence[dict],
    platform_menus: Sequence[dict],
    tenant_menus: Sequence[dict],
    role_presets: Dict[str, dict],
    active_actions: frozenset,
    inactive_actions: frozenset,
) -> None:
    """目录自检：菜单编码唯一、菜单内页签编码唯一、预设引用的页签都存在。

    JSON 外置后少了 Python 字面量的语法期保护，这些结构错误在加载时直接抛出，
    避免带着半份目录启动、把按钮写成无页签的孤儿行。
    """
    menus = list(platform_menus) + list(tenant_menus)
    menu_codes = [menu["code"] for menu in menus]
    duplicates = {code for code in menu_codes if menu_codes.count(code) > 1}
    if duplicates:
        raise ValueError(f"菜单编码重复: {sorted(duplicates)}")

    tabs_by_menu: Dict[str, set] = {}
    for menu in menus:
        codes = [tab["code"] for tab in menu.get("tabs") or []]
        repeated = {code for code in codes if codes.count(code) > 1}
        if repeated:
            raise ValueError(f"{menu['code']} 的页签编码重复: {sorted(repeated)}")
        for tab in menu.get("tabs") or []:
            if not tab.get("code") or not tab.get("name"):
                raise ValueError(f"{menu['code']} 的页签缺少 code 或 name")
        tabs_by_menu[menu["code"]] = set(codes)

    # 空间层级：租户分组与菜单必须标 outside/inside，且菜单要落在同层分组里。
    # 键含 space_level：空间内外允许同名分组，同名不同层不能被后者覆盖
    group_level = {
        (g["scope"], g.get("space_level") or "", g["name"]): g.get("space_level")
        for g in tenant_groups
    }
    for group in tenant_groups:
        if group.get("scope") == SCOPE_PLATFORM:
            continue
        if group.get("space_level") not in SPACE_LEVELS:
            raise ValueError(f"租户分组 {group['name']} 缺少有效的 space_level")
    for menu in tenant_menus:
        level = menu.get("space_level")
        if level not in SPACE_LEVELS:
            raise ValueError(f"{menu['code']} 缺少有效的 space_level")
        group_name = menu.get("group")
        if not group_name:
            continue
        owner_level = group_level.get((menu["scope"], level, group_name))
        if owner_level is None:
            # 存量 business 菜单允许落到 tenant 分组（侧边栏合并两类归属）
            owner_level = group_level.get((SCOPE_TENANT, level, group_name))
        if owner_level is None:
            raise ValueError(f"{menu['code']} 引用了不存在的分组: {group_name}")
        if owner_level != level:
            raise ValueError(
                f"{menu['code']} 的空间层级 {level} 与其分组 {group_name} 的 {owner_level} 不一致"
            )
    for menu in platform_menus:
        if menu.get("space_level"):
            raise ValueError(f"平台菜单 {menu['code']} 不应设置 space_level")

    # 版本启停声明必须引用真实存在的菜单与按钮，写错会让版本切换静默失效
    actions_by_menu: Dict[str, set] = {}
    for menu in menus:
        entries = {(None, action[0]) for action in menu.get("actions") or []}
        for tab in menu.get("tabs") or []:
            entries.update((tab["code"], action[0]) for action in tab.get("actions") or [])
        actions_by_menu[menu["code"]] = entries
    for label, entries in (
        ("active_actions", active_actions),
        ("inactive_actions", inactive_actions),
    ):
        for menu_code, tab_code, action_code in sorted(
            entries, key=lambda item: (item[0], item[1] or "", item[2])
        ):
            if menu_code not in actions_by_menu:
                raise ValueError(f"{label} 引用了不存在的菜单: {menu_code}")
            if (tab_code, action_code) not in actions_by_menu[menu_code]:
                scope = f"{menu_code}:{tab_code}" if tab_code else menu_code
                raise ValueError(
                    f"{label} 引用了 {scope} 下不存在的按钮: {action_code}"
                )

    for role_key, intent in role_presets.items():
        for key in intent:
            if ":" not in key:
                continue
            menu_code, tab_code = key.split(":", 1)
            if menu_code not in tabs_by_menu:
                raise ValueError(f"预设角色 {role_key} 引用了不存在的菜单: {menu_code}")
            if tab_code not in tabs_by_menu[menu_code]:
                raise ValueError(f"预设角色 {role_key} 引用了不存在的页签: {key}")


class Catalog:
    """一份装载并自检过的播种输入。"""

    def __init__(self, path: Path):
        self.path = Path(path)
        with self.path.open(encoding="utf-8") as fh:
            data = json.load(fh)

        self.menu_groups: List[dict] = list(data.get("menu_groups") or [])
        self.platform_menus: List[dict] = _normalize_menus(data.get("platform_menus") or [])
        self.tenant_menus: List[dict] = _normalize_menus(data.get("tenant_menus") or [])
        self.role_presets: Dict[str, Dict[str, object]] = dict(data.get("role_presets") or {})
        self.removed_actions = _normalize_switches(
            data.get("removed_actions", []), "removed_actions"
        )
        self.inactive_actions = _normalize_switches(
            data.get("inactive_actions", []), "inactive_actions"
        )
        self.active_actions = _normalize_switches(
            data.get("active_actions", []), "active_actions"
        )
        self.removed_tabs = frozenset(tuple(pair) for pair in data.get("removed_tabs", []))
        self.menu_index: Dict[str, dict] = {
            menu["code"]: menu for menu in (self.platform_menus + self.tenant_menus)
        }
        _validate_catalog(
            self.menu_groups,
            self.platform_menus,
            self.tenant_menus,
            self.role_presets,
            self.active_actions,
            self.inactive_actions,
        )

    def entry_of(
        self, code: Optional[str], former_codes: Optional[Sequence[str]] = None
    ) -> Optional[dict]:
        """认出这条菜单对应目录里的哪一条，认不出返回 None。

        先按当前编码查；再用封存的历史编码兜底——目录菜单的编码一旦被改过，
        当前编码就不在索引里，只能靠 `former_codes` 认领。
        """
        entry = self.menu_index.get((code or "").strip())
        if entry is not None:
            return entry
        for old in former_codes or []:
            if not isinstance(old, str):
                continue
            entry = self.menu_index.get(old.strip())
            if entry is not None:
                return entry
        return None


_CATALOGS: Dict[str, Catalog] = {}


def _default_catalog_path() -> Path:
    """宿主注入的企业完整目录优先；未注入用包内 base.json。"""
    configured = optional("catalog_path") or optional("catalog_overlay_path")
    return Path(configured) if configured else BASE_CATALOG_PATH


def get_catalog(path: Optional[Path] = None) -> Catalog:
    """按路径装载并缓存目录；同一路径只读一次文件。"""
    resolved = Path(path) if path is not None else _default_catalog_path()
    key = str(resolved.resolve())
    catalog = _CATALOGS.get(key)
    if catalog is None:
        catalog = Catalog(resolved)
        _CATALOGS[key] = catalog
    return catalog


def reload_catalogs() -> None:
    _CATALOGS.clear()


# ═══════════════════════════════════════════════════════════════════════
# 播种实现
# ═══════════════════════════════════════════════════════════════════════


def _upsert_group(
    db: Session,
    spec: dict,
    existing: Dict[Tuple[str, str, str], PermissionMenuGroup],
) -> PermissionMenuGroup:
    # 键含 space_level：空间内外允许同名分组（如两侧都有「工作台」），
    # 与 permission_menu_groups 的 (scope, space_level, name) 唯一索引保持一致。
    key = (spec["scope"], spec.get("space_level") or "", spec["name"])
    group = existing.get(key)
    if group is None:
        group = PermissionMenuGroup(
            scope=spec["scope"],
            space_level=spec.get("space_level"),
            name=spec["name"],
            name_en=spec["name_en"],
            description=spec["description"],
            sort=spec["sort"],
        )
        db.add(group)
        db.flush()
        existing[key] = group
    else:
        group.name_en = spec["name_en"]
        group.description = spec["description"]
        # 排序与空间层级以目录为准：两者都是结构性字段，不涉及运营手工状态
        group.sort = spec["sort"]
        group.space_level = spec.get("space_level")
    return group


def _upsert_menu(
    db: Session,
    spec: dict,
    groups: Dict[Tuple[str, str, str], PermissionMenuGroup],
    existing: Dict[str, PermissionMenu],
    default_scope: str,
) -> PermissionMenu:
    flags = spec.get("flags") or {}
    menu = existing.get(spec["code"])
    # 平台菜单 specs 不写 scope 字段（固定 platform），租户菜单 specs 自带 scope
    scope = spec.get("scope") or default_scope
    group_id = None
    if spec.get("group"):
        group = groups.get((scope, spec.get("space_level") or "", spec["group"]))
        if group is None and scope == SCOPE_BUSINESS:
            # 存量 business 菜单允许落到 tenant 分组里：租户端侧边栏合并两类归属，
            # 分组本身按 tenant 维护，没必要为兼容编码再复制一份同名分组。
            group = groups.get((SCOPE_TENANT, spec.get("space_level") or "", spec["group"]))
        group_id = group.id if group else None

    if menu is None:
        menu = PermissionMenu(
            code=spec["code"],
            scope=scope,
            space_level=spec.get("space_level"),
            name=spec["name"],
            name_en=spec["name_en"],
            group_id=group_id,
            path=spec.get("path"),
            icon=spec.get("icon"),
            active_icon=spec.get("active_icon"),
            sort=spec["sort"],
            is_active=not flags.get("is_deprecated", False),
            is_hidden=flags.get("is_hidden", False),
            is_deprecated=flags.get("is_deprecated", False),
            is_personal=flags.get("is_personal", False),
        )
        db.add(menu)
        db.flush()
        existing[spec["code"]] = menu
        return menu

    # 已存在：目录为权威，每次播种都回写名称、英文名、空间层级、分组、路由、
    # 图标、排序与启用/隐藏状态，运营在界面的修改重启后会被目录值校正。
    menu.space_level = spec.get("space_level")
    menu.name = spec["name"]
    menu.name_en = spec["name_en"]
    menu.group_id = group_id
    menu.path = spec.get("path")
    menu.icon = spec.get("icon")
    menu.active_icon = spec.get("active_icon")
    menu.sort = spec["sort"]
    menu.is_active = not flags.get("is_deprecated", False)
    menu.is_hidden = flags.get("is_hidden", False)
    if flags.get("is_deprecated"):
        menu.is_deprecated = True
    if flags.get("is_personal"):
        menu.is_personal = True
    return menu


def _align_legacy_tab_codes(db: Session, menu: PermissionMenu, specs: Sequence[dict]) -> None:
    """把存量页签的 code 改回目录里声明的英文编码。

    中间有一版把页签 code 取成了中文页签名（code == name）。这里按 name 认领规格里的
    英文 code，就地改名并同步 permission_actions.tab_code 与
    role_permissions.tab_code；不同步会让按钮从权限树消失、历史授权变成孤儿。
    幂等：code 已与规格一致的页签直接跳过。
    """
    tabs = [dict(t) for t in (menu.tabs or []) if isinstance(t, dict)]
    if not tabs:
        return

    expected = {spec["name"]: spec["code"] for spec in specs if spec.get("code")}
    existing = {t.get("code") for t in tabs if t.get("code")}
    changed = False
    for tab in tabs:
        old_code, name = tab.get("code"), tab.get("name")
        target = expected.get(name)
        if not old_code or not target or old_code == target:
            continue
        if target in existing:
            logger.warning(f"页签编码回迁冲突，已跳过: {menu.code}:{old_code} -> {target}")
            continue
        tab["code"] = target
        existing.discard(old_code)
        existing.add(target)
        changed = True
        db.query(PermissionAction).filter(
            PermissionAction.menu_id == menu.id, PermissionAction.tab_code == old_code
        ).update({PermissionAction.tab_code: target}, synchronize_session=False)
        db.query(RolePermission).filter(
            RolePermission.menu_id == menu.id, RolePermission.tab_code == old_code
        ).update({RolePermission.tab_code: target}, synchronize_session=False)

    if changed:
        menu.tabs = tabs
        db.flush()
        logger.info(f"存量页签编码已回迁到目录声明值: {menu.code}")


def _upsert_tabs(
    menu: PermissionMenu, specs: Sequence[dict], removed_tabs: frozenset = frozenset()
) -> Dict[str, dict]:
    """把页签规格合并进菜单的 tabs jsonb，返回 code → 页签定义。

    页签不单独建表：随菜单一起读写。code 是英文标识（如 data_stats），name 是
    展示名。已有页签按 code 就地更新名称与排序，运营侧改过的 is_active 保留；
    jsonb 里存在但本次 specs 未声明的页签原样保留；removed_tabs 显式下线的摘掉。
    """
    existing: Dict[str, dict] = {}
    removed_codes = {code for menu_code, code in removed_tabs if menu_code == menu.code}
    for tab in menu.tabs or []:
        if isinstance(tab, dict) and tab.get("code"):
            if tab["code"] in removed_codes:
                continue
            existing[tab["code"]] = dict(tab)

    result: Dict[str, dict] = {}
    ordered: List[dict] = []
    for spec in specs:
        code = spec["code"]
        tab = existing.get(code, {})
        tab["code"] = code
        tab["name"] = spec["name"]
        tab["sort"] = spec.get("sort", 0)
        tab.setdefault("is_active", True)
        existing[code] = tab
        ordered.append(tab)
        result[code] = tab

    for code, tab in existing.items():
        if code not in result and code not in removed_codes:
            ordered.append(tab)
            result[code] = tab

    menu.tabs = ordered
    return result


def _upsert_actions(
    db: Session,
    menu: PermissionMenu,
    specs: Sequence[tuple],
    tab_code: Optional[str] = None,
    catalog: Optional[Catalog] = None,
) -> Dict[str, PermissionAction]:
    """按 (menu_id, tab_code, code) 幂等写入按钮，返回 code → action 映射。

    specs 元素为 (code, name) 或 (code, name, group_label)。
    catalog 提供版本开关（active/inactive/removed_actions）；缺省读默认目录。
    """
    if catalog is None:
        catalog = get_catalog()
    query = db.query(PermissionAction).filter(PermissionAction.menu_id == menu.id)
    if tab_code is None:
        query = query.filter(PermissionAction.tab_code.is_(None))
    else:
        query = query.filter(PermissionAction.tab_code == tab_code)
    existing = {a.code: a for a in query.all()}

    if tab_code is not None and specs:
        # 旧结构升级：按钮原本直挂菜单（用 group_label 做视觉分组），现在改成挂在页签下。
        # 必须就地改挂 tab_code，不能新建一行——否则旧行留成无页签的重复按钮，
        # 已授权行也会指向旧 action_id，表现为权限树里同一按钮出现两次。
        adopted = [
            a
            for a in db.query(PermissionAction).filter(
                PermissionAction.menu_id == menu.id,
                PermissionAction.tab_code.is_(None),
                PermissionAction.code.in_([spec[0] for spec in specs]),
            ).all()
            if a.code not in existing
        ]
        for action in adopted:
            action.tab_code = tab_code
            existing[action.code] = action
        if adopted:
            db.query(RolePermission).filter(
                RolePermission.action_id.in_([a.id for a in adopted])
            ).update({RolePermission.tab_code: tab_code}, synchronize_session=False)
            db.flush()

    result: Dict[str, PermissionAction] = {}
    for index, spec in enumerate(specs):
        code, name = spec[0], spec[1]
        group_label = spec[2] if len(spec) > 2 else None
        action = existing.get(code)
        if action is None:
            action = PermissionAction(
                menu_id=menu.id,
                tab_code=tab_code,
                code=code,
                name=name,
                seed_name=name,
                group_label=group_label,
                sort=(index + 1) * 10,
            )
            db.add(action)
            db.flush()
        else:
            # 名称以目录为准：与菜单、页签同口径，每次播种都把 name 校正回代码值。
            # 名称是人读标签，运营改了重启即失效，与菜单名/页签名一致。
            action.name = name
            # seed_name 记录最后一次目录声明值，便于排查运营改过的历史名称。
            action.seed_name = name
            # sort / group_label / is_active / is_deprecated 均保留运营侧值。

        # 版本开关：只有目录显式声明时才覆盖启停，未声明保持运营侧的值
        # 键含页签：两元组开关只作用于菜单级按钮，页签按钮必须写三元组。
        switch_key = (menu.code, tab_code, code)
        if switch_key in catalog.inactive_actions:
            action.is_active = False
        elif switch_key in catalog.active_actions:
            action.is_active = True
        result[code] = action

    # 已移除的能力不在 specs 中，单独处理存量行，保留其历史授权。
    # 按 (菜单, 页签, 按钮) 精确匹配，避免同名按钮跨页签误伤。
    for removed_menu_code, removed_tab_code, removed_action_code in catalog.removed_actions:
        if removed_menu_code != menu.code or removed_tab_code != tab_code:
            continue
        removed_action = existing.get(removed_action_code)
        if removed_action is not None:
            removed_action.is_active = False
            removed_action.is_deprecated = True
    return result


def _retire_platform_grants(db: Session, menus, catalog: Catalog):
    """只撤销明确下线的平台授权，包括已从 specs 消失的页签。"""
    db.flush()
    targets = {code for code, _ in catalog.removed_tabs}
    targets.update(code for code, _, _ in catalog.removed_actions)
    conditions = []
    for code in sorted(targets.intersection(menus)):
        menu = menus[code]
        if menu.scope != SCOPE_PLATFORM:
            continue
        removed = {tab for key, tab in catalog.removed_tabs if key == code}
        if removed:
            menu.tabs = [t for t in menu.tabs or [] if t.get('code') not in removed]
            conditions.append(and_(RolePermission.menu_id == menu.id,
                                   RolePermission.tab_code.in_(removed)))
        retired = []
        for action in db.query(PermissionAction).filter_by(menu_id=menu.id):
            if action.tab_code in removed or (code, action.tab_code, action.code) in catalog.removed_actions:
                action.is_active = False
                action.is_deprecated = True
                retired.append(action.id)
        if retired:
            conditions.append(RolePermission.action_id.in_(retired))
    if not conditions:
        return []
    affected = db.query(RolePermission).filter(
        RolePermission.role_scope == ROLE_SCOPE_PLATFORM, or_(*conditions))
    changed = []
    for (key,) in affected.with_entities(RolePermission.role_key).distinct().order_by(RolePermission.role_key):
        state = db.query(RolePermissionState).filter_by(
            role_scope=ROLE_SCOPE_PLATFORM, role_key=key).with_for_update().first()
        count = affected.filter(RolePermission.role_key == key).delete(synchronize_session='fetch')
        if not count:
            continue
        if state is None:
            state = RolePermissionState(role_scope=ROLE_SCOPE_PLATFORM, role_key=key, revision=0)
            db.add(state)
        state.revision += 1
        changed.append((ROLE_SCOPE_PLATFORM, key))
    return changed


def _seed_menu_specs(
    db: Session,
    specs: Sequence[dict],
    groups: Dict[Tuple[str, str, str], PermissionMenuGroup],
    default_scope: str,
    catalog: Optional[Catalog] = None,
):
    """写入一批菜单及其页签、按钮，返回 code → menu 映射。

    default_scope 用于 specs 中未显式声明 scope 的菜单（平台端菜单固定 platform）。
    """
    if catalog is None:
        catalog = get_catalog()
    existing = {m.code: m for m in db.query(PermissionMenu).filter(
        PermissionMenu.code.in_([s["code"] for s in specs])
    ).all()}
    menus: Dict[str, PermissionMenu] = {}

    for spec in specs:
        menu = _upsert_menu(db, spec, groups, existing, default_scope)
        menus[spec["code"]] = menu

        tabs = spec.get("tabs") or []
        _align_legacy_tab_codes(db, menu, tabs)

        # 最后一个页签下线时，仍需从存量菜单中摘除显式下线的页签。
        if tabs or any(code == menu.code for code, _ in catalog.removed_tabs):
            _upsert_tabs(menu, tabs, catalog.removed_tabs)
            for tab_spec in tabs:
                _upsert_actions(db, menu, tab_spec.get("actions") or (), tab_spec["code"], catalog)

        if spec.get("actions"):
            _upsert_actions(db, menu, spec["actions"], None, catalog)
        else:
            # 无按钮声明也要处理 removed_actions 的存量行（如读按钮下线）
            _upsert_actions(db, menu, (), None, catalog)

    changed = _retire_platform_grants(db, menus, catalog) if default_scope == SCOPE_PLATFORM else []
    db.commit()
    for key in changed:
        permission_cache.invalidate(key)
    if changed:
        logger.info(f'平台目录下线：已更新 {len(changed)} 个角色的授权')
    return menus


def _resolve_grants(
    db: Session, intent: Dict[str, object]
) -> Tuple[List[UUID], List[str], List[UUID]]:
    """把「授权意图」翻译成菜单 id、页签 key（menu_code:tab_code）、按钮 id 列表。"""
    menu_ids: List[UUID] = []
    tab_keys: List[str] = []
    action_ids: List[UUID] = []

    for key, value in intent.items():
        if value is None:
            continue

        if ":" in key:
            menu_code, tab_code = key.split(":", 1)
            menu = db.query(PermissionMenu).filter(PermissionMenu.code == menu_code).first()
            if menu is None:
                logger.warning(f"预设角色引用了不存在的菜单: {menu_code}")
                continue
            known_tabs = {
                tab.get("code") for tab in (menu.tabs or []) if isinstance(tab, dict)
            }
            if tab_code not in known_tabs:
                logger.warning(f"预设角色引用了不存在的页签: {key}")
                continue
            tab_keys.append(f"{menu_code}:{tab_code}")

            actions = (
                db.query(PermissionAction)
                .filter(PermissionAction.menu_id == menu.id, PermissionAction.tab_code == tab_code)
                .all()
            )
            if value == "all":
                action_ids.extend(a.id for a in actions)
            elif isinstance(value, list):
                wanted = set(value)
                action_ids.extend(a.id for a in actions if a.code in wanted)
            continue

        menu = db.query(PermissionMenu).filter(PermissionMenu.code == key).first()
        if menu is None:
            logger.warning(f"预设角色引用了不存在的菜单: {key}")
            continue
        menu_ids.append(menu.id)

        menu_actions = (
            db.query(PermissionAction)
            .filter(PermissionAction.menu_id == menu.id, PermissionAction.tab_code.is_(None))
            .all()
        )
        menu_tabs = [
            tab.get("code") for tab in (menu.tabs or []) if isinstance(tab, dict) and tab.get("code")
        ]

        if value == "all":
            action_ids.extend(a.id for a in menu_actions)
            tab_keys.extend(f"{menu.code}:{code}" for code in menu_tabs)
            tab_actions = (
                db.query(PermissionAction).filter(PermissionAction.menu_id == menu.id).all()
            )
            action_ids.extend(a.id for a in tab_actions)
        elif isinstance(value, list):
            wanted = set(value)
            action_ids.extend(a.id for a in menu_actions if a.code in wanted)

    # 去重并保持稳定顺序
    return (
        list(dict.fromkeys(menu_ids)),
        list(dict.fromkeys(tab_keys)),
        list(dict.fromkeys(action_ids)),
    )


def _role_has_grants(db: Session, role_scope: str, role_key: str) -> bool:
    return (
        db.query(RolePermission.id)
        .filter(RolePermission.role_scope == role_scope, RolePermission.role_key == role_key)
        .first()
        is not None
    )


def _sync_tenant_presets(db: Session, catalog: Catalog) -> None:
    """只在初始化时重置目录内授权，目录外自建项沿用各角色的原选择。"""
    from .grants import _collect_unavailable_grants, normalize_grants

    specs = {m['code']: m for m in catalog.tenant_menus}
    menus = {m.id: m.code for m in db.query(PermissionMenu).filter(
        PermissionMenu.scope.in_((SCOPE_BUSINESS, SCOPE_TENANT)),
        PermissionMenu.code.in_(list(specs)),
    )}
    tabs = set()
    buttons = set()
    for code, spec in specs.items():
        buttons.update((code, None, a[0]) for a in spec.get('actions') or [])
        for tab in spec.get('tabs') or []:
            tabs.add(f"{code}:{tab['code']}")
            buttons.update((code, tab['code'], a[0]) for a in tab.get('actions') or [])
    # 旧按钮会在 normalize_grants 中自动补回父页签，必须与下线页签一起排除。
    retired_tabs = {f'{code}:{tab}' for code, tab in catalog.removed_tabs}
    actions = set()
    retired_actions = set()
    for action in db.query(PermissionAction).filter(PermissionAction.menu_id.in_(list(menus))):
        code = menus[action.menu_id]
        key = (code, action.tab_code, action.code)
        if (code, action.tab_code) in catalog.removed_tabs or key in catalog.removed_actions:
            retired_actions.add(action.id)
        elif key in buttons and not action.is_deprecated:
            actions.add(action.id)

    for role, intent in catalog.role_presets.items():
        if role == TENANT_ROLE_TENANT_ADMIN and intent == {'*': 'all'}:
            selected = set(menus), tabs, actions
        else:
            ids, keys, aids = _resolve_grants(db, intent)
            selected = set(ids).intersection(menus), set(keys) & tabs, set(aids) & actions
        current = load_role_grants(db, ROLE_SCOPE_TENANT, role, use_cache=False)
        target = normalize_grants(
            db, selected[0] | current.menu_ids.difference(menus),
            selected[1] | (current.tab_keys - tabs - retired_tabs),
            selected[2] | (current.action_ids - actions - retired_actions), role_scope=ROLE_SCOPE_TENANT,
        )
        if current != target:
            # save_role_grants 会保留停用项；在同一事务中先摘除明确下线的旧授权。
            if current.tab_keys & retired_tabs or current.action_ids & retired_actions:
                retired = [and_(RolePermission.menu_id == mid, RolePermission.tab_code == tab)
                           for mid, code in menus.items() for menu_code, tab in catalog.removed_tabs
                           if menu_code == code]
                retired.append(RolePermission.action_id.in_(retired_actions))
                db.query(RolePermission).filter(
                    RolePermission.role_scope == ROLE_SCOPE_TENANT,
                    RolePermission.role_key == role, or_(*retired),
                ).delete(synchronize_session='fetch')
            else:
                # 对齐保存时保留的停用授权；明确退役的授权仍按上方逻辑摘除。
                kept = _collect_unavailable_grants(db, ROLE_SCOPE_TENANT, role, selected=target)
                if (current.menu_ids == target.menu_ids | kept.menu_ids
                        and current.tab_keys == target.tab_keys | kept.tab_keys
                        and current.action_ids == target.action_ids | kept.action_ids):
                    continue
            save_role_grants(db, ROLE_SCOPE_TENANT, role, target.menu_ids,
                             target.tab_keys, target.action_ids, updated_by='system')


def _retire_removed_tab_actions(db: Session, catalog: Optional[Catalog] = None) -> int:
    """把已下线页签下的按钮标记停用 + 废弃，返回处理条数。

    行保留、历史授权保留（停用不物理删除），只是不再出现在权限树、
    也不能被新勾选。页签本身由 `_upsert_tabs` 从菜单 tabs 里摘掉。
    """
    if catalog is None:
        catalog = get_catalog()
    retired = 0
    for menu_code, tab_code in sorted(catalog.removed_tabs):
        menu = db.query(PermissionMenu).filter(PermissionMenu.code == menu_code).first()
        if menu is None:
            continue
        rows = (
            db.query(PermissionAction)
            .filter(PermissionAction.menu_id == menu.id)
            .filter(PermissionAction.tab_code == tab_code)
            .all()
        )
        for action in rows:
            if action.is_active or not action.is_deprecated:
                action.is_active = False
                action.is_deprecated = True
                retired += 1
    return retired


def init_permission_catalog(db: Session, catalog_path: Optional[Path] = None):
    """播种菜单目录与角色授权预设（幂等）。

    平台角色仅首次写入；租户角色每次启动恢复内置授权，运行时仍以后台保存为准。

    catalog_path 缺省取宿主注入的企业完整目录，未注入用包内 base.json；
    平台段为空时跳过平台角色授权（社区没有平台角色）。
    """
    catalog = get_catalog(catalog_path)
    logger.info(f"开始初始化角色权限与菜单目录（输入: {catalog.path.name}）...")

    try:
        groups: Dict[Tuple[str, str, str], PermissionMenuGroup] = {
            (g.scope, g.space_level or "", g.name): g
            for g in db.query(PermissionMenuGroup).all()
        }
        for spec in catalog.menu_groups:
            _upsert_group(db, spec, groups)
        db.commit()

        # 平台菜单 specs 不带 scope，按 SCOPE_PLATFORM 落库；租户菜单自带 scope
        if catalog.platform_menus:
            _seed_menu_specs(db, catalog.platform_menus, groups, SCOPE_PLATFORM, catalog)
        retired = _retire_removed_tab_actions(db, catalog)
        if retired:
            logger.info(f"已下线页签下的 {retired} 个按钮已标记停用/废弃")
        db.commit()
        _seed_menu_specs(db, catalog.tenant_menus, groups, SCOPE_BUSINESS, catalog)
        logger.info(
            f"菜单目录播种完成：平台 {len(catalog.platform_menus)} 项，租户 {len(catalog.tenant_menus)} 项，"
            f"分组 {len(catalog.menu_groups)} 个"
        )

        if catalog.platform_menus:
            # 平台管理员：全部平台菜单、页签和按钮
            if not _role_has_grants(db, ROLE_SCOPE_PLATFORM, ROLE_CODE_PLATFORM_ADMIN):
                all_grants = grant_everything(db, ROLE_SCOPE_PLATFORM, ROLE_CODE_PLATFORM_ADMIN, SCOPE_PLATFORM)
                save_role_grants(
                    db,
                    ROLE_SCOPE_PLATFORM,
                    ROLE_CODE_PLATFORM_ADMIN,
                    all_grants.menu_ids,
                    all_grants.tab_keys,
                    all_grants.action_ids,
                    updated_by="system",
                )
                logger.info("平台管理员角色已授予全部平台权限")

            # 运营专员：能进入的菜单给只读访问，默认不编辑角色权限映射
            if not _role_has_grants(db, ROLE_SCOPE_PLATFORM, ROLE_CODE_OPERATIONS_SPECIALIST):
                read_only_menus = [
                    row[0]
                    for row in db.query(PermissionMenu.id)
                    .filter(PermissionMenu.scope == SCOPE_PLATFORM)
                    .filter(PermissionMenu.is_deprecated.is_(False))
                    .all()
                ]
                save_role_grants(
                    db,
                    ROLE_SCOPE_PLATFORM,
                    ROLE_CODE_OPERATIONS_SPECIALIST,
                    read_only_menus,
                    [],
                    [],
                    updated_by="system",
                )
                logger.info(f"运营专员角色已授予只读菜单 {len(read_only_menus)} 项")

        _sync_tenant_presets(db, catalog)

    except Exception as e:
        db.rollback()
        logger.error(f"初始化角色权限与菜单目录失败: {e}", exc_info=True)
        raise


__all__ = [
    "Catalog",
    "get_catalog",
    "init_permission_catalog",
    "reload_catalogs",
]