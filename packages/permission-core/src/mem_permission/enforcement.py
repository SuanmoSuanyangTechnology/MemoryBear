"""权限鉴权依赖：平台端与租户端共用同一套判定，授权来源由 Provider 决定。

三对显式工厂，按接口所属层级选，不按读/写选：

    require_platform_menu / _tab / _action
    require_tenant_menu / _tab / _action

判定顺序：菜单 → 页签 → 按钮。目录与授权都从 ``providers.get_provider()`` 取：
两版共用唯一的 ``DatabaseGrantsProvider``（查六表）；版本差异只在播种输入
（社区 identity 按 base.json 播种，企业宿主播种完整目录）。

宿主依赖（当前用户、数据库会话、空间成员模型、平台角色）全部经
``runtime`` 注入，本模块不 import 任何宿主模块。
"""

from __future__ import annotations

import inspect
import os
import sys
from typing import Callable, Iterator, List, Optional, Tuple

from fastapi import Depends, HTTPException, Request, status
from fastapi.routing import APIRoute
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session

from .constants import (
    ROLE_SCOPE_PLATFORM,
    ROLE_SCOPE_TENANT,
    SCOPE_PLATFORM,
    TENANT_MENU_SCOPES,
    TENANT_ROLE_SPACE_ADMIN,
    TENANT_ROLE_SPACE_MEMBER,
    TENANT_ROLE_TENANT_ADMIN,
)
from .runtime import (
    get_current_platform_admin as _platform_admin_dependency,
    get_current_user as _current_user_dependency,
    get_db as _get_db_dependency,
    lazy_logger,
    optional as _host_optional,
    resource_guard as _resource_guard,
    role_code_of as _role_code_of,
    workspace_member_model as _workspace_member_model,
    workspace_role as _workspace_role,
)

logger = lazy_logger()

# 强制模式：off 不判、shadow 只记录、enforce 拒绝。
ENFORCEMENT_OFF = "off"
ENFORCEMENT_SHADOW = "shadow"
ENFORCEMENT_ENFORCE = "enforce"
_ENFORCEMENT_MODES = (ENFORCEMENT_OFF, ENFORCEMENT_SHADOW, ENFORCEMENT_ENFORCE)


def _enforcement_mode(menu_code: str) -> str:
    """当前声明该按哪种模式执行。

    命中 `PERMISSION_ENFORCE_MODULES` 覆盖列表就强制 `enforce`，否则取
    `PERMISSION_ENFORCEMENT` 全局值。取值非法时按 `enforce` 处理：宁可误拒，
    不可误放。两个变量每次判定读一次，测试可以临时改环境变量而不必重新导入。
    """

    modules = {
        item.strip()
        for item in (os.environ.get("PERMISSION_ENFORCE_MODULES") or "").split(",")
        if item.strip()
    }
    if menu_code == "platform.system_logs" or menu_code in modules:
        return ENFORCEMENT_ENFORCE

    mode = (os.environ.get("PERMISSION_ENFORCEMENT") or ENFORCEMENT_ENFORCE).strip().lower()
    if mode not in _ENFORCEMENT_MODES:
        logger.warning(f"PERMISSION_ENFORCEMENT 取值非法：{mode}，按 enforce 处理")
        return ENFORCEMENT_ENFORCE
    return mode


def resolve_tenant_role(db: Session, user) -> str:
    """解析租户账号在当前上下文的唯一有效角色。

    优先级：租户管理员（is_superuser）→ 当前空间管理员 → 空间成员。
    社区版把空间管理员表达为 manager 成员行，与企业版同一张表。
    """

    if getattr(user, "is_superuser", False):
        return TENANT_ROLE_TENANT_ADMIN

    workspace_id = getattr(user, "current_workspace_id", None)
    member_model = _workspace_member_model()
    if workspace_id is None or member_model is None:
        return TENANT_ROLE_SPACE_MEMBER

    member = (
        db.query(member_model)
        .filter(
            member_model.user_id == user.id,
            member_model.workspace_id == workspace_id,
            member_model.is_active.is_(True),
        )
        .first()
    )
    return _member_role(member)


async def resolve_tenant_role_async(db: AsyncSession, user) -> str:
    if getattr(user, 'is_superuser', False):
        return TENANT_ROLE_TENANT_ADMIN
    model = _workspace_member_model()
    workspace = getattr(user, 'current_workspace_id', None)
    if model is None or workspace is None:
        return TENANT_ROLE_SPACE_MEMBER
    member = await db.scalar(select(model).where(
        model.user_id == user.id, model.workspace_id == workspace, model.is_active.is_(True),
    ).limit(1))
    return _member_role(member)


def _member_role(member) -> str:
    if member is None:
        return TENANT_ROLE_SPACE_MEMBER

    workspace_role = _workspace_role()
    manager_value = getattr(workspace_role, "manager", "manager") if workspace_role else "manager"
    member_role = getattr(member.role, "value", member.role)
    if member_role == getattr(manager_value, "value", manager_value):
        return TENANT_ROLE_SPACE_ADMIN
    return TENANT_ROLE_SPACE_MEMBER


PERMISSION_DENIED_ERROR = "permission_denied"


class PermissionDeniedError(HTTPException):
    """权限拒绝：对外稳定机器码 permission_denied，内部原因只进日志。

    设计 §5.4：不同拒绝原因不得通过响应文案区分（防探测菜单/资源是否存在）；
    内部原因由 _forbidden 记入日志并附 trace，前端凭 X-Trace-Id 反查。
    宿主（premium plugin / ops·notification error_handlers）注册专用 handler
    输出统一信封；未注册的宿主回落通用 HTTPException 处理。
    """

    def __init__(self) -> None:
        super().__init__(status_code=status.HTTP_403_FORBIDDEN, detail=PERMISSION_DENIED_ERROR)


def _trace_id() -> str:
    resolver = _host_optional("trace_id_of")
    if resolver is not None:
        try:
            return resolver() or "-"
        except Exception:  # noqa: BLE001 - trace 取不到不能影响鉴权
            return "-"
    # 未注入时兜底 observability_core（core 服务均依赖）；都没有则 "-"。
    try:
        from observability_core.trace import get_trace_id

        return get_trace_id() or "-"
    except Exception:  # noqa: BLE001
        return "-"


def _forbidden(reason: str = PERMISSION_DENIED_ERROR) -> PermissionDeniedError:
    logger.info("鉴权拒绝 trace=%s reason=%s", _trace_id(), reason)
    return PermissionDeniedError()


def _check(
    db: Optional[Session],
    role_scope: str,
    role_key: str,
    menu_code: str,
    tab_code: Optional[str],
    action_code: Optional[str],
) -> None:
    """核心判定：同一份目录与授权里按菜单 → 页签 → 按钮匹配。"""

    from .providers import get_provider

    provider = get_provider()
    target = provider.resolve_target(db, menu_code)
    _validate_target(target, role_scope, menu_code)
    granted = provider.load(db, role_scope, role_key)
    _match_grants(target, granted, role_scope, role_key, menu_code, tab_code, action_code)


async def _check_async(db: AsyncSession, role_scope: str, role_key: str, menu_code: str,
                       tab_code: Optional[str], action_code: Optional[str]) -> None:
    from .providers import get_provider, PresetGrantsProvider

    provider = get_provider()
    if isinstance(provider, PresetGrantsProvider):
        return _check(db, role_scope, role_key, menu_code, tab_code, action_code)
    target = await provider.resolve_target_async(db, menu_code)
    _validate_target(target, role_scope, menu_code)
    granted = await provider.load_async(db, role_scope, role_key)
    _match_grants(target, granted, role_scope, role_key, menu_code, tab_code, action_code)


def _validate_target(target, role_scope, menu_code):
    allowed_scopes = (
        (SCOPE_PLATFORM,) if role_scope == ROLE_SCOPE_PLATFORM else TENANT_MENU_SCOPES
    )
    if target is None or target.scope not in allowed_scopes:
        raise _forbidden(f"menu_unregistered_or_cross_scope:{menu_code}")
    if not target.usable:
        raise _forbidden(f"menu_unavailable:{menu_code}")


def _match_grants(target, granted, role_scope, role_key, menu_code, tab_code, action_code):
    if not granted.has_menu(menu_code):
        raise _forbidden(f"menu_not_granted:{role_scope}:{role_key}:{menu_code}")

    if tab_code:
        if tab_code not in target.tabs:
            raise _forbidden(f"tab_unregistered_or_inactive:{menu_code}:{tab_code}")
        if not granted.has_tab(menu_code, tab_code):
            raise _forbidden(f"tab_not_granted:{role_scope}:{role_key}:{menu_code}:{tab_code}")

    if action_code:
        if (tab_code, action_code) not in target.actions:
            raise _forbidden(f"action_unregistered_or_inactive:{menu_code}:{tab_code}:{action_code}")
        if not granted.has_action(menu_code, tab_code, action_code):
            raise _forbidden(
                f"action_not_granted:{role_scope}:{role_key}:{menu_code}:{tab_code}:{action_code}"
            )


def _resolve_bindings(
    db: Optional[Session],
    role_scope: str,
    menu_code: str,
    tab_code: Optional[str],
    action_code: Optional[str],
) -> Tuple[Optional[dict], Optional[str]]:
    """把一条依赖声明解析成目录里真实的 (菜单, 页签, 按钮)，用于启动对账。

    返回 `(binding, None)` 表示合法；`(None, reason)` 表示对不上。
    企业读库（运营新增的按钮同样算合法挂载点），社区读 base.json。
    """

    from .providers import get_provider

    provider = get_provider()
    target = provider.resolve_target(db, menu_code)
    if target is None:
        return None, f"菜单 {menu_code} 不存在"

    allowed_scopes = (
        (SCOPE_PLATFORM,) if role_scope == ROLE_SCOPE_PLATFORM else TENANT_MENU_SCOPES
    )
    if target.scope not in allowed_scopes:
        side = "平台" if role_scope == ROLE_SCOPE_PLATFORM else "租户"
        return None, (
            f"菜单 {menu_code} 属于 {target.scope}，不能用{side}端依赖声明"
            f"（{side}端只接受 {'/'.join(allowed_scopes)}）"
        )
    # 对账用「已登记且未废弃」口径：版本开关停用的按钮仍是合法挂载点，
    # 运行时鉴权（_check）照旧按可用集合拒绝，两者语义不同不能共用一个集合。
    if tab_code is not None and tab_code not in target.binding_tabs:
        return None, f"页签 {menu_code}:{tab_code} 未在该菜单的 tabs 中登记"
    if action_code is not None and (tab_code, action_code) not in target.binding_actions:
        where = f"{menu_code}:{tab_code}" if tab_code else f"{menu_code}（直挂菜单）"
        return None, f"按钮 {where} action={action_code} 未登记"

    return {
        "menu_code": menu_code,
        "tab_code": tab_code,
        "action_code": action_code,
    }, None


def _authorize(
    scope: str,
    db: Optional[Session],
    current_identity,
    menu_code: str,
    tab_code: Optional[str],
    action_code: Optional[str],
    *,
    target_tenant_role: Optional[str] = None,
) -> None:
    """按模式判权；跨空间操作可传入已按目标空间解析的租户角色。"""

    mode = _enforcement_mode(menu_code)
    if mode == ENFORCEMENT_OFF:
        return
    try:
        if scope == ROLE_SCOPE_PLATFORM:
            role_key = _role_code_of(current_identity)
            if not role_key:
                raise _forbidden(
                    f"platform_role_missing:{getattr(current_identity, 'username', '')}"
                )
        elif target_tenant_role is not None:
            role_key = target_tenant_role
        else:
            role_key = resolve_tenant_role(db, current_identity)
        _check(db, scope, role_key, menu_code, tab_code, action_code)
    except HTTPException:
        if mode == ENFORCEMENT_SHADOW:
            logger.warning(
                "权限影子拒绝（shadow，本次不拦截）：scope=%s menu=%s tab=%s action=%s caller=%s",
                scope,
                menu_code,
                tab_code,
                action_code,
                getattr(current_identity, "username", None),
            )
            return
        raise


async def _authorize_async(
    scope: str, db: AsyncSession, current_identity, menu_code: str,
    tab_code: Optional[str], action_code: Optional[str], *,
    target_tenant_role: Optional[str] = None,
) -> None:
    mode = _enforcement_mode(menu_code)
    if mode == ENFORCEMENT_OFF:
        return
    try:
        if scope == ROLE_SCOPE_PLATFORM:
            role_key = _role_code_of(current_identity)
            if not role_key:
                raise _forbidden(f"platform_role_missing:{getattr(current_identity, 'username', '')}")
        elif target_tenant_role is not None:
            role_key = target_tenant_role
        else:
            role_key = await resolve_tenant_role_async(db, current_identity)
        await _check_async(db, scope, role_key, menu_code, tab_code, action_code)
    except HTTPException:
        if mode != ENFORCEMENT_SHADOW:
            raise
        logger.warning(
            '权限影子拒绝（shadow，本次不拦截）：scope=%s menu=%s tab=%s action=%s caller=%s',
            scope, menu_code, tab_code, action_code, getattr(current_identity, 'username', None),
        )


ReadTarget = Tuple[str, Optional[str], Optional[str]]


def mark_permission_session(db: AsyncSession) -> None:
    """Opt in only for a dedicated read session; never mark a business session."""
    db.info['mem_permission.read_only'] = True


async def release_permission_session(db) -> None:
    # close() detaches loaded identities before releasing the transaction, so a
    # second gate can still read them. Unmarked, shared units of work stay intact.
    if isinstance(db, AsyncSession) and getattr(db, 'info', {}).get('mem_permission.read_only') is True:
        await db.close()


def _build(
    scope: str,
    menu_code: str,
    action_code: Optional[str],
    tab_code: Optional[str],
    *,
    resource_guard_name: str = "none",
    alternatives: Tuple[ReadTarget, ...] = (),
    allow_authenticated: bool = False,
    read_result: Optional[str] = None,
) -> Callable:
    """平台 / 租户共用的依赖构造器。

    声明信息挂在返回函数的 `__permission_spec__` 上，不在装饰期往清单里追加：
    清单由启动期遍历 `app.routes` 反推（`collect_declarations`），这样路由组级
    挂载时清单条数与真实路由数一致。
    """

    async def _dep(
        request: Request,
        current_identity=Depends(
            _platform_admin_dependency()
            if scope == ROLE_SCOPE_PLATFORM
            else _current_user_dependency()
        ),
        db: Session | AsyncSession | None = Depends(_get_db_dependency()),
    ):
        try:
            return await _evaluate(request, current_identity, db)
        finally:
            await release_permission_session(db)

    async def _evaluate(request, current_identity, db):
        # Only the authenticated host can select the API Key face. Keep the
        # creator identity for resource guards; never infer it from a URL/header.
        matched = (menu_code, tab_code, action_code)
        if not (scope == ROLE_SCOPE_TENANT and getattr(request.state, "is_api_key", False) is True):
            try:
                if isinstance(db, AsyncSession):
                    await _authorize_async(scope, db, current_identity, *matched)
                else:
                    _authorize(scope, db, current_identity, *matched)
            except PermissionDeniedError:
                if not alternatives and not allow_authenticated:
                    raise
                if scope == ROLE_SCOPE_PLATFORM:
                    role = _role_code_of(current_identity)
                elif isinstance(db, AsyncSession):
                    role = await resolve_tenant_role_async(db, current_identity)
                else:
                    role = resolve_tenant_role(db, current_identity)
                if not role:
                    raise
                # 备选权限必须真正命中，不能因其模块处于 shadow/off 而放行。
                for target in alternatives:
                    try:
                        if isinstance(db, AsyncSession):
                            await _check_async(db, scope, role, *target)
                        else:
                            _check(db, scope, role, *target)
                    except PermissionDeniedError:
                        continue
                    matched = target
                    break
                else:
                    if not allow_authenticated:
                        raise
                    matched = None
        if resource_guard_name != "none":
            guard = _resource_guard(resource_guard_name)
            if guard is None:
                raise RuntimeError(f"资源守卫未注册: {resource_guard_name}")
            result = guard(request, current_identity, db)
            if inspect.isawaitable(result):
                result = await result
            allowed = result.allowed if hasattr(result, "allowed") else result
            if allowed is False:
                raise _forbidden(f"resource_scope_denied:{resource_guard_name}")
        if read_result == 'menu':
            return matched[0]
        if read_result == 'tab':
            return matched[:2]
        return matched if read_result == 'target' else current_identity

    # 只取调用方文件:行，别用 inspect.stack()：本函数在启动期被调用上百次，
    # 那时栈深几百层、模块表接近饱和，inspect.getmodule 会逐帧遍历，实测把
    # 导入期从 18s 拖到 167s。sys._getframe(2) 与 stack()[2] 指向同一帧。
    frame = sys._getframe(2)
    setattr(
        _dep,
        PERMISSION_SPEC_ATTR,
        {
            "scope": scope,
            "menu_code": menu_code,
            "tab_code": tab_code,
            "action_code": action_code,
            "resource_guard": resource_guard_name,
            "alternatives": alternatives,
            "declared_at": f"{os.path.basename(frame.f_code.co_filename)}:{frame.f_lineno}",
        },
    )
    return _dep


# 声明信息在依赖函数上的属性名。反推时按它识别「这是一个权限依赖」。
PERMISSION_SPEC_ATTR = "__permission_spec__"

# 豁免标记：受控前缀内不套菜单鉴权的路由用 @exempt("理由") 显式标注。
EXEMPT_ATTR = "__permission_exempt__"

# 受控前缀：只有落在这里面的路由才要求有权限声明。
CONTROLLED_PREFIXES: Tuple[str, ...] = (
    "/sys/admins",
    "/sys/alert-audience-types",
    "/sys/alert-events",
    "/sys/alert-metrics",
    "/sys/alert-rules",
    "/sys/connectors",
    "/sys/market/categories",
    "/sys/market/imports",
    "/sys/market/mcp",
    "/sys/market/resources",
    "/sys/market/submissions",
    "/sys/menu-groups",
    "/sys/menus",
    "/sys/memory-lite",
    "/sys/notification-channels",
    "/sys/notification-templates",
    "/sys/notifications",
    "/sys/orders",
    "/sys/package-plans",
    "/sys/permission-tree",
    "/sys/platform-roles",
    "/sys/resource-packs",
    "/sys/roles",
    "/sys/sidebar",
    "/sys/speedbear",
    "/sys/sso",
    "/sys/system-logs",
    "/sys/tenants",
    "/sys/uploads",
    "/sys/version-notes",
    "/sys/workspace_models",
)

# 启动期反推出来的声明清单。由 `collect_declarations` 整表重建，不手工 append。
PERMISSION_DECLARATIONS: List[dict] = []


def exempt(reason: str) -> Callable:
    """标记受控前缀内不需要菜单鉴权的路由。"""

    def _decorator(endpoint: Callable) -> Callable:
        setattr(endpoint, EXEMPT_ATTR, reason)
        return endpoint

    return _decorator


def require_platform_menu(menu_code: str) -> Callable:
    """平台端页面级接口：只校验菜单访问权。"""

    return _build(ROLE_SCOPE_PLATFORM, menu_code, None, None)


def require_platform_tab(menu_code: str, tab_code: str) -> Callable:
    """平台端页签内读接口：校验菜单 + 页签。"""

    return _build(ROLE_SCOPE_PLATFORM, menu_code, None, tab_code)


def require_platform_action(
    menu_code: str, action_code: str, tab_code: Optional[str] = None
) -> Callable:
    """平台端写操作接口：校验菜单 + 按钮。"""

    return _build(ROLE_SCOPE_PLATFORM, menu_code, action_code, tab_code)


def require_either_platform_action(
    menu_code: str, primary_action: str, alternate_action: str, tab_code: Optional[str] = None
) -> Callable:
    """平台端写接口：同一菜单下两个按钮权限命中任意一个即可。"""
    return _build(
        ROLE_SCOPE_PLATFORM,
        menu_code,
        primary_action,
        tab_code,
        alternatives=((menu_code, tab_code, alternate_action),),
        read_result="target",
    )


def require_tenant_menu(menu_code: str, *, resource_guard: str = "none") -> Callable:
    """租户端页面级接口：只校验菜单访问权。"""

    return _build(ROLE_SCOPE_TENANT, menu_code, None, None, resource_guard_name=resource_guard)


def require_tenant_tab(
    menu_code: str, tab_code: str, *, resource_guard: str = "none"
) -> Callable:
    """租户端页签内读接口：校验菜单 + 页签。"""

    return _build(
        ROLE_SCOPE_TENANT, menu_code, None, tab_code, resource_guard_name=resource_guard
    )


def require_either_tenant_tab(
    primary: Tuple[str, str], alternate: Tuple[str, str], *, resource_guard: str
) -> Callable:
    """共用查询返回命中的菜单和页签，两者都有时优先原管理页签。"""
    return _build(ROLE_SCOPE_TENANT, primary[0], None, primary[1],
                  resource_guard_name=resource_guard, alternatives=((*alternate, None),), read_result='tab')


def require_tenant_read(primary: ReadTarget, *alternatives: ReadTarget,
                        resource_guard: str = 'none', allow_authenticated: bool = False) -> Callable:
    """返回命中的 (菜单, 页签, 按钮)，仅登录态的基础查询返回 None。"""
    menu, tab, action = primary
    return _build(ROLE_SCOPE_TENANT, menu, action, tab, resource_guard_name=resource_guard,
                  alternatives=alternatives, allow_authenticated=allow_authenticated, read_result='target')


def require_either_platform_menu(primary: str, alternate: str) -> Callable:
    return _build(ROLE_SCOPE_PLATFORM, primary, None, None,
                  alternatives=((alternate, None, None),), read_result='menu')


def require_tenant_action(
    menu_code: str,
    action_code: str,
    tab_code: Optional[str] = None,
    *,
    resource_guard: str = "none",
) -> Callable:
    """租户端写操作接口：校验菜单 + 按钮。"""

    return _build(
        ROLE_SCOPE_TENANT, menu_code, action_code, tab_code, resource_guard_name=resource_guard
    )


def _endpoint_location(endpoint: Callable) -> str:
    """接口定义所在的文件:行，用于启动报错和影响面反查。"""

    try:
        filename = inspect.getsourcefile(endpoint) or inspect.getfile(endpoint)
        lineno = inspect.getsourcelines(endpoint)[1]
    except (OSError, TypeError):
        return "unknown"
    return f"{os.path.basename(filename)}:{lineno}"


def _iter_permission_specs(dependant) -> Iterator[dict]:
    """递归收集一条路由依赖链上的权限声明。"""

    for sub in getattr(dependant, "dependencies", None) or []:
        spec = getattr(getattr(sub, "call", None), PERMISSION_SPEC_ATTR, None)
        if spec is not None:
            yield spec
            for menu, tab, action in spec.get('alternatives', ()):
                yield {**spec, 'menu_code': menu, 'tab_code': tab, 'action_code': action}
        else:
            yield from _iter_permission_specs(sub)


def _iter_api_routes(app) -> Iterator[APIRoute]:
    for route in getattr(app, "routes", None) or []:
        if isinstance(route, APIRoute):
            yield route


def _methods_of(route: APIRoute) -> List[str]:
    methods = sorted((route.methods or set()) - {"HEAD", "OPTIONS"})
    return methods or ["GET"]


def _path_in_prefixes(path: str, prefixes: Tuple[str, ...]) -> bool:
    """按路径段判断前缀，避免 `/sys/admin②` 之类误命中。"""

    return any(path == prefix or path.startswith(prefix + "/") for prefix in prefixes)


def collect_declarations(app, service: str = "platform_admin") -> List[dict]:
    """启动期遍历 `app.routes` 反推权限声明，整表重建 `PERMISSION_DECLARATIONS`。"""

    PERMISSION_DECLARATIONS.clear()
    for route in _iter_api_routes(app):
        caller = _endpoint_location(route.endpoint)
        seen = set()
        for spec in _iter_permission_specs(route.dependant):
            key = (spec["scope"], spec["menu_code"], spec["tab_code"], spec["action_code"])
            if key in seen:
                continue
            seen.add(key)
            for method in _methods_of(route):
                PERMISSION_DECLARATIONS.append(
                    {
                        "service": service,
                        "method": method,
                        "path": route.path,
                        "scope": spec["scope"],
                        "menu_code": spec["menu_code"],
                        "tab_code": spec["tab_code"],
                        "action_code": spec["action_code"],
                        "resource_guard": spec.get("resource_guard", "none"),
                        "exposure": (
                            "platform"
                            if spec["scope"] == ROLE_SCOPE_PLATFORM
                            else "tenant"
                        ),
                        "caller": caller,
                        "mounted_at": spec["declared_at"],
                    }
                )
    return PERMISSION_DECLARATIONS


def find_unregistered_routes(app, prefixes: Optional[Tuple[str, ...]] = None) -> List[str]:
    """受控前缀内既没有权限声明、也没有显式豁免的路由。"""

    scope_prefixes = CONTROLLED_PREFIXES if prefixes is None else prefixes
    problems: List[str] = []
    for route in _iter_api_routes(app):
        if not _path_in_prefixes(route.path, scope_prefixes):
            continue
        if any(True for _ in _iter_permission_specs(route.dependant)):
            continue
        if getattr(route.endpoint, EXEMPT_ATTR, None):
            continue
        problems.append(
            f"{','.join(_methods_of(route))} {route.path} —— 位于受控前缀 "
            f"{'/'.join(scope_prefixes)} 内，但既没有 require_* 权限依赖，也没有 @exempt(理由)"
        )
    return problems


def prepare_route_declarations(app, service: str = "platform_admin") -> List[str]:
    """启动期一次做完：反推登记 + 查漏。返回问题清单，空表示可以启动。"""

    collect_declarations(app, service=service)
    return find_unregistered_routes(app)


def validate_declarations(db: Optional[Session]) -> List[str]:
    """启动期对账：逐条核对登记过的依赖声明是否与目录一致。"""

    problems: List[str] = []
    for item in PERMISSION_DECLARATIONS:
        where = f"{item['scope']} {item['menu_code']}"
        if item["tab_code"]:
            where += f":{item['tab_code']}"
        if item["action_code"]:
            where += f" action={item['action_code']}"
        _binding, reason = _resolve_bindings(
            db, item["scope"], item["menu_code"], item["tab_code"], item["action_code"]
        )
        if reason:
            problems.append(f"{where}（声明于 {item['caller']}）：{reason}")
    return problems


__all__ = [
    "CONTROLLED_PREFIXES",
    "EXEMPT_ATTR",
    "PERMISSION_DECLARATIONS",
    "PERMISSION_DENIED_ERROR",
    "PERMISSION_SPEC_ATTR",
    "PermissionDeniedError",
    "collect_declarations",
    "exempt",
    "find_unregistered_routes",
    "prepare_route_declarations",
    "resolve_tenant_role",
    "require_platform_menu",
    "require_platform_tab",
    "require_platform_action",
    "require_either_platform_action",
    "require_tenant_menu",
    "require_tenant_tab",
    "require_tenant_action",
    "validate_declarations",
]
