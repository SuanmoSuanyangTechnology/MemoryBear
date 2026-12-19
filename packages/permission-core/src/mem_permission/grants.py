"""角色授权读取、归一化与保存（两版共用，随 core 开源）。

三件事：

1. 读取：把角色已授权行聚成 {(menu_id), (menu_code:tab_code), (action_id)} 三个集合，
   带进程内 TTL 缓存，事务提交后失效。页签下沉到菜单 jsonb 后没有独立主键，
   页签身份用 `menu_code:tab_code` 字符串表达。
2. 归一化：保存时按依赖规则补齐与清理，保证库里永远不存在
   「有按钮、无页签或无菜单」的孤儿授权。
3. 有效权限：把「角色授权」与「菜单全局启停」合并成一次判定结果——
   菜单全局停用后即使角色有授权也不可访问。

缓存说明：进程内 TTL 缓存只解决单进程内重复读；多副本部署下保存后
其它进程最多延迟 TTL 才生效。本模块由 premium/ops/notification 的
permission_service 薄壳 re-export，行为与企业既有实现逐字一致。
"""
import threading
import time
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Set, Tuple
from uuid import UUID

from sqlalchemy import delete, event, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, SessionTransaction

from .constants import (
    ROLE_CODE_PLATFORM_ADMIN,
    ROLE_SCOPE_PLATFORM,
    ROLE_SCOPE_TENANT,
    SCOPE_PLATFORM,
    TENANT_MENU_SCOPES,
)
from .model import (
    PermissionAction,
    PermissionMenu,
    RolePermission,
    RolePermissionState,
)
from .runtime import lazy_logger

logger = lazy_logger()

# 权限缓存 TTL（秒）。保存后本进程立即失效，其它进程最迟 TTL 后生效。
PERMISSION_CACHE_TTL_SECONDS = 30


@dataclass
class RoleGrants:
    """某个角色已授权的三层目标集合

    tab_keys 用 `menu_code:tab_code` 表达：页签下沉到菜单 jsonb 后没有独立主键，
    用菜单编码 + 页签编码当稳定引用键，重新播种换 UUID 也不会打穿授权。
    """

    menu_ids: Set[UUID] = field(default_factory=set)
    tab_keys: Set[str] = field(default_factory=set)
    action_ids: Set[UUID] = field(default_factory=set)

    def is_empty(self) -> bool:
        return not (self.menu_ids or self.tab_keys or self.action_ids)

    def as_dict(self) -> dict:
        return {
            "menus": [str(i) for i in sorted(self.menu_ids, key=str)],
            "tabs": sorted(self.tab_keys),
            "actions": [str(i) for i in sorted(self.action_ids, key=str)],
        }


@dataclass
class EffectivePermissions:
    """某角色在当前菜单目录下的有效权限

    actions 只包含「菜单可用且角色已授权」的按钮；
    usable_menus 是全局启用且未废弃的菜单。
    """

    menu_ids: Set[UUID] = field(default_factory=set)
    tab_keys: Set[str] = field(default_factory=set)
    action_ids: Set[UUID] = field(default_factory=set)
    usable_menu_ids: Set[UUID] = field(default_factory=set)

    def has_menu(self, menu_id: UUID) -> bool:
        return menu_id in self.usable_menu_ids and menu_id in self.menu_ids

    def has_tab(self, tab_key: str) -> bool:
        return tab_key in self.tab_keys

    def has_action(self, action_id: UUID) -> bool:
        return action_id in self.action_ids


class PermissionError_(ValueError):
    """权限域业务错误（避免与内建 PermissionError 冲突）"""

    def __init__(self, message: str, code: Optional[str] = None, status_code: int = 400):
        super().__init__(message)
        self.code = code
        self.status_code = status_code


# ─── 缓存 ───────────────────────────────────────────────────────────────


class _PermissionCache:
    def __init__(self, ttl: int = PERMISSION_CACHE_TTL_SECONDS):
        self._ttl = ttl
        self._data: Dict[Tuple[str, str], Tuple[float, RoleGrants]] = {}
        self._lock = threading.Lock()
        self.generation = 0

    def get(self, key: Tuple[str, str]) -> Optional[RoleGrants]:
        with self._lock:
            hit = self._data.get(key)
            if hit is None:
                return None
            expires_at, grants = hit
            if expires_at < time.monotonic():
                self._data.pop(key, None)
                return None
            return grants

    def put(self, key: Tuple[str, str], grants: RoleGrants, generation: Optional[int] = None) -> None:
        with self._lock:
            # 旧查询可能跨越提交点，失效后不能再回填其结果。
            if generation is not None and generation != self.generation:
                return
            self._data[key] = (time.monotonic() + self._ttl, grants)

    def invalidate(self, key: Optional[Tuple[str, str]] = None) -> None:
        with self._lock:
            self.generation += 1
            if key is None:
                self._data.clear()
            else:
                self._data.pop(key, None)


permission_cache = _PermissionCache()
_PENDING = 'mem_permission.pending_grants'


def _grants_committed(db: Session) -> None:
    # SAVEPOINT 释放也触发 after_commit；此时只把待失效键交给父事务。
    tx = db.get_nested_transaction() or db.get_transaction()
    pending = db.info.get(_PENDING)
    if not pending or tx not in pending:
        return
    keys = pending.pop(tx)
    if tx.parent is not None:
        pending.setdefault(tx.parent, set()).update(keys)
    else:
        for key in keys:
            permission_cache.invalidate(key)


def _grants_ended(db: Session, tx: SessionTransaction) -> None:
    # 回滚和 close 不触发 after_commit，丢弃对应的待办，避免污染复用的会话。
    pending = db.info.get(_PENDING)
    if pending is not None:
        pending.pop(tx, None)
        if not pending:
            db.info.pop(_PENDING, None)


def _invalidate_on_commit(db: Session, key: Tuple[str, str]) -> None:
    if not event.contains(db, 'after_commit', _grants_committed):
        event.listen(db, 'after_commit', _grants_committed)
        event.listen(db, 'after_transaction_end', _grants_ended)
    tx = db.get_nested_transaction() or db.get_transaction()
    db.info.setdefault(_PENDING, {}).setdefault(tx, set()).add(key)


# ─── 读取 ───────────────────────────────────────────────────────────────


def _platform_catalog(db: Session) -> RoleGrants:
    """平台可授权节点。子级必须挂在有效父级下。"""
    menus = db.query(PermissionMenu.id, PermissionMenu.code, PermissionMenu.tabs).filter_by(
        scope=SCOPE_PLATFORM, is_active=True, is_deprecated=False).all()
    actions = db.query(PermissionAction.id, PermissionAction.menu_id, PermissionAction.tab_code).filter(
        PermissionAction.menu_id.in_([row[0] for row in menus]), PermissionAction.is_active.is_(True),
        PermissionAction.is_deprecated.is_(False))
    return _platform_grants(menus, actions)


def _platform_grants(menus, actions) -> RoleGrants:
    codes = {mid: code for mid, code, _ in menus}
    tabs = {f"{code}:{tab['code']}" for _, code, entries in menus for tab in entries or []
            if tab.get('code') and tab.get('is_active', True) and not tab.get('is_deprecated')}
    return RoleGrants(menu_ids=set(codes), tab_keys=tabs, action_ids={
        aid for aid, mid, tab in actions if not tab or f'{codes[mid]}:{tab}' in tabs})


def load_role_grants(
    db: Session, role_scope: str, role_key: str, use_cache: bool = True
) -> RoleGrants:
    """读取角色已授权集合。"""
    cache_key = (role_scope, role_key)
    # 写事务内读自己的变更，且不向其它请求发布未提交授权。
    if any(cache_key in keys for keys in db.info.get(_PENDING, {}).values()):
        use_cache = False
    if use_cache:
        generation = permission_cache.generation
        cached = permission_cache.get(cache_key)
        if cached is not None:
            return cached

    rows = (
        db.query(
            RolePermission.menu_id,
            RolePermission.tab_code,
            RolePermission.action_id,
            PermissionMenu.code,
            PermissionAction.menu_id,
            PermissionAction.tab_code,
        )
        .join(PermissionMenu, PermissionMenu.id == RolePermission.menu_id)
        .outerjoin(PermissionAction, PermissionAction.id == RolePermission.action_id)
        .filter(
            RolePermission.role_scope == role_scope,
            RolePermission.role_key == role_key,
        )
        .all()
    )

    allowed = _platform_catalog(db) if role_scope == ROLE_SCOPE_PLATFORM else None
    grants = _role_grants(rows, allowed)
    if use_cache:
        permission_cache.put(cache_key, grants, generation)
    return grants


def _role_grants(rows, allowed) -> RoleGrants:
    grants = RoleGrants()
    for menu_id, tab_code, action_id, menu_code, owner, parent in rows:
        if allowed is not None:
            if menu_id not in allowed.menu_ids:
                continue
            if tab_code and f'{menu_code}:{tab_code}' not in allowed.tab_keys:
                continue
            if action_id and (action_id not in allowed.action_ids or owner != menu_id or parent != tab_code):
                continue
        if menu_id:
            grants.menu_ids.add(menu_id)
        if tab_code:
            grants.tab_keys.add(f"{menu_code}:{tab_code}")
        if action_id:
            grants.action_ids.add(action_id)

    return grants


async def load_role_grants_async(db, role_scope: str, role_key: str) -> RoleGrants:
    """请求期异步读取；管理员全量按当前目录计算，不写入角色缓存。"""
    key = (role_scope, role_key)
    admin = key == (ROLE_SCOPE_PLATFORM, ROLE_CODE_PLATFORM_ADMIN)
    cacheable = not admin and not any(key in keys for keys in db.info.get(_PENDING, {}).values())
    if cacheable:
        generation = permission_cache.generation
        cached = permission_cache.get(key)
        if cached is not None:
            return cached

    allowed = None
    if role_scope == ROLE_SCOPE_PLATFORM:
        allowed = await _platform_catalog_async(db)
        if admin:
            return allowed

    rows = await db.execute(
        select(RolePermission.menu_id, RolePermission.tab_code, RolePermission.action_id,
               PermissionMenu.code, PermissionAction.menu_id, PermissionAction.tab_code)
        .join(PermissionMenu, PermissionMenu.id == RolePermission.menu_id)
        .outerjoin(PermissionAction, PermissionAction.id == RolePermission.action_id)
        .where(RolePermission.role_scope == role_scope, RolePermission.role_key == role_key)
    )
    grants = _role_grants(rows, allowed)
    if cacheable:
        permission_cache.put(key, grants, generation)
    return grants


def load_effective_permissions(
    db: Session, role_scope: str, role_key: str, use_cache: bool = True
) -> EffectivePermissions:
    """合并角色授权与目录可用状态。

    平台管理员按平台目录读时计算，不依赖首次播种留下的授权行；新菜单随目录
    变更立即可见。普通角色使用已保存授权，停用或废弃的菜单、页签和按钮均失效。
    """
    is_platform_admin = (
        role_scope == ROLE_SCOPE_PLATFORM and role_key == ROLE_CODE_PLATFORM_ADMIN
    )
    grants = (
        grant_everything(db, role_scope, role_key, SCOPE_PLATFORM)
        if is_platform_admin
        else load_role_grants(db, role_scope, role_key, use_cache=use_cache)
    )

    menu_rows = (
        db.query(
            PermissionMenu.id,
            PermissionMenu.code,
            PermissionMenu.tabs,
            PermissionMenu.is_active,
            PermissionMenu.is_deprecated,
        )
        .filter(PermissionMenu.id.in_(grants.menu_ids or [None]))
        .all()
    )
    usable_menu_ids = {
        menu_id
        for menu_id, _code, _tabs, is_active, is_deprecated in menu_rows
        if is_active and not is_deprecated
    }
    usable_menu_codes = {code for menu_id, code, _tabs, _active, _deprecated in menu_rows if menu_id in usable_menu_ids}

    disabled_tab_keys = {
        f"{code}:{tab['code']}"
        for menu_id, code, tabs, _active, _deprecated in menu_rows
        if menu_id in usable_menu_ids
        for tab in tabs or []
        if isinstance(tab, dict) and tab.get("code")
        and (not tab.get("is_active", True) or tab.get("is_deprecated"))
    }
    effective_tab_keys = {
        key for key in grants.tab_keys
        if key.split(":", 1)[0] in usable_menu_codes and key not in disabled_tab_keys
    }

    effective_action_ids: Set[UUID] = set()
    if grants.action_ids:
        actions = (
            db.query(PermissionAction.id, PermissionAction.menu_id, PermissionAction.tab_code)
            .filter(
                PermissionAction.id.in_(grants.action_ids),
                PermissionAction.menu_id.in_(usable_menu_ids or [None]),
                PermissionAction.is_active.is_(True),
                PermissionAction.is_deprecated.is_(False),
            )
            .all()
        )
        menu_code_by_id = {menu_id: code for menu_id, code, *_rest in menu_rows}
        effective_action_ids = {
            action_id
            for action_id, menu_id, tab_code in actions
            if not tab_code
            or f"{menu_code_by_id[menu_id]}:{tab_code}" not in disabled_tab_keys
        }

    return EffectivePermissions(
        menu_ids=set(grants.menu_ids),
        tab_keys=effective_tab_keys,
        action_ids=effective_action_ids,
        usable_menu_ids=usable_menu_ids,
    )


# ─── 归一化 ─────────────────────────────────────────────────────────────


def _menu_scopes_for_role(role_scope: Optional[str]) -> Optional[Tuple[str, ...]]:
    """角色归属允许授权的目录归属；None 表示不校验。"""
    if role_scope == ROLE_SCOPE_PLATFORM:
        return (SCOPE_PLATFORM,)
    if role_scope == ROLE_SCOPE_TENANT:
        return TENANT_MENU_SCOPES
    return None


def normalize_grants(
    db: Session,
    menu_ids: Iterable[UUID],
    tab_keys: Iterable[str],
    action_ids: Iterable[UUID],
    role_scope: Optional[str] = None,
    *, explicit_parents: bool = False,
) -> RoleGrants:
    """按依赖规则归一化一次保存请求。

    整集合保存传 explicit_parents=True，丢弃未勾选父级的子项。默认规则：

    - 勾选任意按钮，自动补齐所属页签（如有）和菜单；
    - 只有页签、没有菜单时，自动补齐菜单（页签必然属于某个菜单）；
    - 只有菜单时，不自动勾选页签和按钮（只读）；
    - 不存在「有按钮、无菜单／页签」的结果——补齐后仍无法归属的 id 直接拒绝。

    tab_keys 为 `menu_code:tab_code`；页签下沉到菜单 jsonb 后没有独立主键。
    """
    selected = RoleGrants(set(menu_ids or ()), set(tab_keys or ()), set(action_ids or ()))
    actions = db.execute(_selected_actions(selected)).all() if selected.action_ids else []
    menus = db.execute(_selected_menus(selected, actions)).all() if not selected.is_empty() else []
    return _normalize_rows(selected, actions, menus, role_scope, explicit_parents)


def _selected_actions(selected: RoleGrants):
    return (
        select(PermissionAction.id, PermissionAction.menu_id, PermissionAction.tab_code,
               PermissionMenu.code)
        .join(PermissionMenu, PermissionMenu.id == PermissionAction.menu_id)
        .where(PermissionAction.id.in_(selected.action_ids))
    )


def _selected_menus(selected: RoleGrants, actions):
    menu_ids = selected.menu_ids | {row[1] for row in actions}
    codes = {key.split(':', 1)[0] for key in selected.tab_keys}
    return select(PermissionMenu.id, PermissionMenu.code, PermissionMenu.tabs,
                  PermissionMenu.scope).where(or_(
        PermissionMenu.id.in_(menu_ids), PermissionMenu.code.in_(codes),
    ))


def _normalize_rows(selected, actions, menus, role_scope, explicit_parents):
    menu_ids = set(selected.menu_ids)
    tab_keys = set(selected.tab_keys)
    action_ids = set(selected.action_ids)

    # 1. 校验并补齐按钮 → 页签 + 菜单
    if action_ids:
        found = {row[0]: (row[1], row[2], row[3]) for row in actions if row[0] in action_ids}
        missing = action_ids - set(found)
        if missing:
            raise PermissionError_(
                f"按钮不存在: {', '.join(str(i) for i in sorted(missing, key=str))}",
                code="action_not_found",
            )
        for action_id, (menu_id, tab_code, menu_code) in found.items():
            if explicit_parents:
                if menu_id not in menu_ids or (tab_code and f'{menu_code}:{tab_code}' not in tab_keys):
                    action_ids.discard(action_id)
                continue
            menu_ids.add(menu_id)
            if tab_code:
                tab_keys.add(f"{menu_code}:{tab_code}")

    # 2. 校验页签 → 菜单（页签必须真的存在于该菜单的 tabs jsonb 里）
    if tab_keys:
        wanted: Dict[str, Set[str]] = {}
        for key in tab_keys:
            if ":" not in key:
                raise PermissionError_(f"页签标识不合法: {key}", code="invalid_tab_key")
            menu_code, tab_code = key.split(":", 1)
            wanted.setdefault(menu_code, set()).add(tab_code)

        known = {row[1]: (row[0], row[2] or []) for row in menus}
        resolved: Set[str] = set()
        for menu_code, tab_codes in wanted.items():
            entry = known.get(menu_code)
            if entry is None:
                raise PermissionError_(f"菜单不存在: {menu_code}", code="menu_not_found")
            menu_id, tabs_json = entry
            if explicit_parents and menu_id not in menu_ids:
                continue
            existing_codes = {tab.get("code") for tab in tabs_json if tab.get("code")}
            unknown = tab_codes - existing_codes
            if unknown:
                raise PermissionError_(
                    f"页签不存在: {menu_code}:{', '.join(sorted(unknown))}",
                    code="tab_not_found",
                )
            menu_ids.add(menu_id)
            resolved.update(f"{menu_code}:{code}" for code in tab_codes)
        tab_keys = resolved

    # 3. 校验菜单，并确认目录对象与角色归属同侧
    if menu_ids:
        scope_by_id = {row[0]: row[3] for row in menus if row[0] in menu_ids}
        missing = menu_ids - set(scope_by_id)
        if missing:
            raise PermissionError_(
                f"菜单不存在: {', '.join(str(i) for i in sorted(missing, key=str))}",
                code="menu_not_found",
            )
        allowed_scopes = _menu_scopes_for_role(role_scope)
        if allowed_scopes is not None:
            cross = sorted({s for s in scope_by_id.values() if s not in allowed_scopes})
            if cross:
                raise PermissionError_(
                    f"角色归属与菜单归属不一致: {', '.join(cross)}",
                    code="scope_mismatch",
                )

    return RoleGrants(menu_ids=menu_ids, tab_keys=tab_keys, action_ids=action_ids)


def _grants_to_rows(
    role_scope: str, role_key: str, grants: RoleGrants, db: Session
) -> List[RolePermission]:
    """把归一化结果展开成待写入的行。

    菜单行：tab_code 与 action_id 均为空；
    页签行：tab_code 有值，action_id 为空；
    按钮行：action_id 有值，同时冗余写入 tab_code 便于查询。
    """
    codes = {key.split(':', 1)[0] for key in grants.tab_keys}
    menus = db.execute(select(PermissionMenu.code, PermissionMenu.id).where(
        PermissionMenu.code.in_(codes))) if codes else []
    actions = db.execute(_selected_actions(grants)) if grants.action_ids else []
    return _grant_rows(role_scope, role_key, grants, {k: v for k, v in menus}, actions)


def _grant_rows(role_scope, role_key, grants, menu_ids_by_code, actions):
    rows: List[RolePermission] = []

    for menu_id in grants.menu_ids:
        rows.append(
            RolePermission(
                role_scope=role_scope,
                role_key=role_key,
                menu_id=menu_id,
                tab_code=None,
                action_id=None,
            )
        )

    for tab_key in sorted(grants.tab_keys):
        menu_code, tab_code = tab_key.split(":", 1)
        if menu_code not in menu_ids_by_code:
            continue
        rows.append(
            RolePermission(
                role_scope=role_scope,
                role_key=role_key,
                menu_id=menu_ids_by_code[menu_code],
                tab_code=tab_code,
                action_id=None,
            )
        )

    for action_id, menu_id, tab_code, _ in actions:
        if action_id in grants.action_ids:
            rows.append(
                RolePermission(
                    role_scope=role_scope,
                    role_key=role_key,
                    menu_id=menu_id,
                    tab_code=tab_code,
                    action_id=action_id,
                )
            )

    return rows


def _collect_unavailable_grants(db: Session, role_scope: str, role_key: str,
                                selected: Optional[RoleGrants] = None) -> RoleGrants:
    """取回该角色已授权、但目标节点当前不可用的历史授权行。

    菜单、页签、按钮三层都要取：权限树会过滤掉停用/废弃节点，前端提交集合里
    不含它们，整集合替换若只写提交集合，这些行就被静默删掉，重新启用后也
    无法恢复。
    """
    return _unavailable(db.execute(_history_query(role_scope, role_key)), selected)


def _history_query(role_scope, role_key):
    return (
        select(
            RolePermission.menu_id,
            RolePermission.tab_code,
            RolePermission.action_id,
            PermissionMenu.code,
            PermissionMenu.is_active,
            PermissionMenu.is_deprecated,
            PermissionMenu.tabs,
            PermissionAction.is_active,
            PermissionAction.is_deprecated,
        )
        .join(PermissionMenu, PermissionMenu.id == RolePermission.menu_id)
        .outerjoin(PermissionAction, PermissionAction.id == RolePermission.action_id)
        .filter(
            RolePermission.role_scope == role_scope,
            RolePermission.role_key == role_key,
        )
    )


def _unavailable(rows, selected=None):
    kept = RoleGrants()
    for (
        menu_id,
        tab_code,
        action_id,
        menu_code,
        menu_active,
        menu_deprecated,
        menu_tabs,
        action_active,
        action_deprecated,
    ) in rows:
        menu_unavailable = not menu_active or menu_deprecated
        # 页签不可用：页签停用，或页签已不在菜单 tabs 里
        tab_state = None
        if tab_code:
            for tab in menu_tabs or []:
                if isinstance(tab, dict) and tab.get("code") == tab_code:
                    tab_state = tab.get("is_active", True)
                    break
        tab_unavailable = tab_code is not None and tab_state is not True
        action_unavailable = bool(action_active is False or action_deprecated)

        if action_id is not None and not (
            menu_unavailable or tab_unavailable or action_unavailable
        ):
            continue
        if tab_code is None and action_id is None and not menu_unavailable:
            continue
        # 页签行：菜单与页签都还可用时必须跳过，否则整集合替换会把运营刚取消的
        # 页签勾选原样补回，页签变成取消不掉。
        if action_id is None and tab_code is not None and not (
            menu_unavailable or tab_unavailable
        ):
            continue

        if selected is not None:
            # 不用隐藏子项恢复用户已取消的可选父级。
            if not menu_unavailable and menu_id not in selected.menu_ids:
                continue
            if (not menu_unavailable and tab_code and not tab_unavailable
                    and f'{menu_code}:{tab_code}' not in selected.tab_keys):
                continue
        # 父级一并补回：按钮行脱离菜单行/页签行就失去了归属表达
        kept.menu_ids.add(menu_id)
        if tab_code:
            kept.tab_keys.add(f"{menu_code}:{tab_code}")
        if action_id is not None:
            kept.action_ids.add(action_id)

    return kept


async def _platform_catalog_async(db: AsyncSession) -> RoleGrants:
    menus = (await db.execute(select(
        PermissionMenu.id, PermissionMenu.code, PermissionMenu.tabs,
    ).filter_by(scope=SCOPE_PLATFORM, is_active=True, is_deprecated=False))).all()
    actions = await db.execute(select(
        PermissionAction.id, PermissionAction.menu_id, PermissionAction.tab_code,
    ).where(
        PermissionAction.menu_id.in_([row[0] for row in menus]),
        PermissionAction.is_active.is_(True), PermissionAction.is_deprecated.is_(False),
    ))
    return _platform_grants(menus, actions)


def _initial_state(db, role_scope, role_key):
    if db.get_bind(mapper=RolePermissionState).dialect.name == 'sqlite':
        from sqlalchemy.dialects.sqlite import insert
    else:
        from sqlalchemy.dialects.postgresql import insert
    return (
        insert(RolePermissionState)
        .values(role_scope=role_scope, role_key=role_key, revision=0)
        .on_conflict_do_nothing(index_elements=['role_scope', 'role_key'])
        .returning(RolePermissionState)
    )


def _check_revision(state, expected_revision):
    if state is None or (expected_revision is not None and expected_revision != state.revision):
        raise PermissionError_(
            "权限映射已被他人修改，请刷新后重试",
            code="revision_conflict",
            status_code=409,
        )


def _prepare_save(role_scope, selected, allowed, history, actions, menus):
    if allowed is not None:
        stale = _unavailable(history)
        if (selected.menu_ids - allowed.menu_ids - stale.menu_ids
                or selected.tab_keys - allowed.tab_keys - stale.tab_keys
                or selected.action_ids - allowed.action_ids - stale.action_ids):
            _normalize_rows(selected, actions, menus, role_scope, False)
            raise PermissionError_('权限已下线，请刷新后重试', code='permission_unavailable')
        selected.menu_ids &= allowed.menu_ids
        selected.tab_keys &= allowed.tab_keys
        selected.action_ids &= allowed.action_ids
    current = _normalize_rows(selected, actions, menus, role_scope, True)
    kept = _unavailable(history, current)
    merged = RoleGrants(current.menu_ids | kept.menu_ids, current.tab_keys | kept.tab_keys,
                        current.action_ids | kept.action_ids)
    return merged, current if allowed is not None else merged


async def save_role_grants_async(
    db: AsyncSession,
    role_scope: str,
    role_key: str,
    menu_ids: Iterable[UUID] = (),
    tab_keys: Iterable[str] = (),
    action_ids: Iterable[UUID] = (),
    expected_revision: Optional[int] = None,
    updated_by: Optional[str] = None,
    commit: bool = True,
) -> Tuple[RoleGrants, int]:
    """原生异步整集合保存；commit=False 时由调用方将审计与授权一起提交。"""
    state = await db.scalar(select(RolePermissionState).filter_by(
        role_scope=role_scope, role_key=role_key,
    ).with_for_update().execution_options(populate_existing=True))
    if state is None:
        state = await db.scalar(_initial_state(db, role_scope, role_key))
    _check_revision(state, expected_revision)
    selected = RoleGrants(set(menu_ids or ()), set(tab_keys or ()), set(action_ids or ()))
    allowed = await _platform_catalog_async(db) if role_scope == ROLE_SCOPE_PLATFORM else None
    history = (await db.execute(_history_query(role_scope, role_key))).all()
    actions = (await db.execute(_selected_actions(selected))).all() if selected.action_ids else []
    menus = (await db.execute(_selected_menus(selected, actions))).all() if not selected.is_empty() else []
    grants, response = _prepare_save(role_scope, selected, allowed, history, actions, menus)
    ids = {row[3]: row[0] for row in history}
    ids.update({row[1]: row[0] for row in menus})
    # 补齐因停用而未随请求提交的历史按钮，整批查询，不逐项读取。
    missing = grants.action_ids - {row[0] for row in actions}
    if missing:
        actions.extend((await db.execute(_selected_actions(RoleGrants(action_ids=missing)))).all())
    await db.execute(delete(RolePermission).filter_by(
        role_scope=role_scope, role_key=role_key,
    ).execution_options(synchronize_session=False))
    db.add_all(_grant_rows(role_scope, role_key, grants, ids, actions))
    revision = state.revision = state.revision + 1
    state.updated_by = updated_by
    # 仅注册 Session 生命周期事件，所有 SQL 都由 AsyncSession 执行。
    _invalidate_on_commit(db.sync_session, (role_scope, role_key))
    await db.flush()
    if commit:
        await db.commit()
    return response, revision


def save_role_grants(
    db: Session,
    role_scope: str,
    role_key: str,
    menu_ids: Iterable[UUID] = (),
    tab_keys: Iterable[str] = (),
    action_ids: Iterable[UUID] = (),
    expected_revision: Optional[int] = None,
    updated_by: Optional[str] = None,
    commit: bool = True,
) -> Tuple[RoleGrants, int]:
    """整集合保存角色授权。

    保存作用于当前角色的完整授权集合，不因滚动或折叠只保存可见部分。

    Args:
        expected_revision: 前端携带的修订号。与库里不一致时拒绝，避免并发覆盖
            （后提交者收到冲突提示，不产生半套映射）。
        commit: 是否在本函数内提交。调用方需要把审计写进同一事务时传 ``False``，
            由调用方统一提交。

    Returns:
        (归一化后的授权集合, 新的修订号)
    """
    state = (
        db.query(RolePermissionState)
        .filter(
            RolePermissionState.role_scope == role_scope,
            RolePermissionState.role_key == role_key,
        )
        .with_for_update()
        .first()
    )

    if state is None:
        # FOR UPDATE 无法锁住缺失行。只处理同一角色的首次插入竞争，保留外层事务。
        state = db.scalar(_initial_state(db, role_scope, role_key))
    _check_revision(state, expected_revision)
    selected = RoleGrants(set(menu_ids or ()), set(tab_keys or ()), set(action_ids or ()))
    allowed = _platform_catalog(db) if role_scope == ROLE_SCOPE_PLATFORM else None
    history = db.execute(_history_query(role_scope, role_key)).all()
    actions = db.execute(_selected_actions(selected)).all() if selected.action_ids else []
    menus = db.execute(_selected_menus(selected, actions)).all() if not selected.is_empty() else []
    grants, response = _prepare_save(role_scope, selected, allowed, history, actions, menus)

    # 整集合替换：先删后插，避免增量 diff 漏项
    db.query(RolePermission).filter(
        RolePermission.role_scope == role_scope,
        RolePermission.role_key == role_key,
    ).delete(synchronize_session=False)

    for row in _grants_to_rows(role_scope, role_key, grants, db):
        db.add(row)

    state.revision = state.revision + 1
    state.updated_by = updated_by
    _invalidate_on_commit(db, (role_scope, role_key))
    if commit:
        db.commit()
    else:
        # 宿主可能关闭 autoflush；保证同一事务后续查询可见新行。
        db.flush()

    logger.info(
        f"角色授权保存完成: {role_scope}:{role_key} revision={state.revision} "
        f"menus={len(grants.menu_ids)} tabs={len(grants.tab_keys)} actions={len(grants.action_ids)}"
    )
    return (response if role_scope == ROLE_SCOPE_PLATFORM else grants), state.revision


def grant_everything(
    db: Session, role_scope: str, role_key: str, menu_scope: Optional[str] = None
) -> RoleGrants:
    """把某归属下全部菜单、页签、按钮授予角色（平台管理员预设全量用）。"""
    if role_scope == ROLE_SCOPE_PLATFORM and menu_scope in (None, SCOPE_PLATFORM):
        return _platform_catalog(db)
    query = db.query(PermissionMenu.id, PermissionMenu.code, PermissionMenu.tabs)
    if menu_scope is not None:
        query = query.filter(PermissionMenu.scope == menu_scope)
    menu_rows = query.all()
    if not menu_rows:
        return RoleGrants()

    menu_ids = [row[0] for row in menu_rows]
    tab_keys: List[str] = []
    for _menu_id, menu_code, tabs_json in menu_rows:
        for tab in tabs_json or []:
            code = tab.get("code")
            if code:
                tab_keys.append(f"{menu_code}:{code}")
    action_ids = [
        row[0]
        for row in db.query(PermissionAction.id).filter(PermissionAction.menu_id.in_(menu_ids)).all()
    ]
    return RoleGrants(
        menu_ids=set(menu_ids), tab_keys=set(tab_keys), action_ids=set(action_ids)
    )


def get_role_revision(db: Session, role_scope: str, role_key: str) -> int:
    state = (
        db.query(RolePermissionState)
        .filter(
            RolePermissionState.role_scope == role_scope,
            RolePermissionState.role_key == role_key,
        )
        .first()
    )
    return state.revision if state else 0


__all__ = [
    "PERMISSION_CACHE_TTL_SECONDS",
    "RoleGrants",
    "EffectivePermissions",
    "PermissionError_",
    "permission_cache",
    "load_role_grants",
    "load_effective_permissions",
    "normalize_grants",
    "save_role_grants",
    "save_role_grants_async",
    "grant_everything",
    "get_role_revision",
]