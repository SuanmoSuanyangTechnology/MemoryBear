"""宿主适配层：公共包不 import 任何宿主，全部依赖由宿主注入。

约定：宿主在**导入路由模块之前**调用 `configure(...)`，然后从本包取
`require_platform_* / require_tenant_*`。路由装饰期需要拿到身份与数据库依赖，
晚于这个顺序注入会拿到占位函数并直接报错，不会静默放行。

注入项（按需）：

    get_db                     数据库 Session 依赖（生成器或普通函数）
    get_current_user           租户端当前用户依赖
    get_current_platform_admin 平台端当前管理员依赖
    platform_admin_model       平台管理员模型（读 role 关系用）
    workspace_member_model     空间成员模型（推导租户角色）
    workspace_role             空间角色枚举
    role_code_of               (identity) -> 平台角色编码
    logger                     宿主 logger，缺省用 logging.getLogger
    catalog_overlay_path       企业目录覆盖文件；缺省只读包内 base.json
    service                    服务标识，写进声明清单
"""

from __future__ import annotations

import logging
from typing import Any, Callable, Optional

_HOST: dict[str, Any] = {}

_FALLBACK_LOGGER_NAME = "mem_permission"

# 对象级守卫：名字 → (request, identity, db) -> bool | GuardDecision | awaitable
_RESOURCE_GUARDS: dict[str, Callable] = {}


def register_resource_guard(name: str, guard: Callable) -> None:
    """登记对象级守卫。

    守卫负责「这条记录是否属于调用者」——菜单/按钮权限只回答「能不能做这类
    操作」，两者必须分开判，否则有菜单权限的人能跨空间改数据。
    """
    _RESOURCE_GUARDS[name] = guard


def resource_guard(name: str) -> Optional[Callable]:
    return _RESOURCE_GUARDS.get(name)


def configure(**deps: Any) -> None:
    """登记宿主依赖；值为 None 的项忽略，便于同名多服务共用一个装配函数。"""

    _HOST.update({key: value for key, value in deps.items() if value is not None})


def host() -> dict[str, Any]:
    return _HOST


def reset() -> None:
    _HOST.clear()


class _LazyLogger:
    """每次调用时解析宿主 logger。

    `seed` / `enforcement` 在 import 期就取 logger，而 `configure()` 通常发生在
    之后；import 期取到的值会永久钉在兜底 logger 上，宿主的 handler 与级别全丢。
    """

    def _logger(self) -> logging.Logger:
        configured = _HOST.get("logger")
        if configured is not None:
            return configured
        return logging.getLogger(_FALLBACK_LOGGER_NAME)

    def debug(self, *args: Any, **kwargs: Any) -> None:
        self._logger().debug(*args, **kwargs)

    def info(self, *args: Any, **kwargs: Any) -> None:
        self._logger().info(*args, **kwargs)

    def warning(self, *args: Any, **kwargs: Any) -> None:
        self._logger().warning(*args, **kwargs)

    def error(self, *args: Any, **kwargs: Any) -> None:
        self._logger().error(*args, **kwargs)

    def exception(self, *args: Any, **kwargs: Any) -> None:
        self._logger().exception(*args, **kwargs)


def lazy_logger() -> _LazyLogger:
    return _LazyLogger()


def _missing(name: str) -> Callable:
    def _dependency(*_args: Any, **_kwargs: Any):
        raise RuntimeError(
            f"权限公共包未配置宿主依赖 {name}：请在导入路由之前调用 "
            f"mem_permission.runtime.configure(...)"
        )

    return _dependency


def dependency(name: str) -> Callable:
    """取宿主依赖；未注入时返回占位函数，调用即报错而不是静默放行。"""

    configured = _HOST.get(name)
    return configured if configured is not None else _missing(name)


def optional(name: str) -> Optional[Any]:
    return _HOST.get(name)


def get_current_user() -> Callable:
    return dependency("get_current_user")


def get_current_platform_admin() -> Callable:
    return dependency("get_current_platform_admin")


def get_db() -> Callable:
    return dependency("get_db")


def workspace_member_model() -> Optional[Any]:
    return _HOST.get("workspace_member_model")


def workspace_role() -> Optional[Any]:
    return _HOST.get("workspace_role")


def platform_admin_model() -> Optional[Any]:
    return _HOST.get("platform_admin_model")


def role_code_of(identity: Any) -> Optional[str]:
    resolver = _HOST.get("role_code_of")
    if resolver is None:
        if identity is None:
            return None
        role = getattr(identity, "role", None)
        return getattr(role, "code", None)
    return resolver(identity)


def catalog_overlay_path() -> Optional[Any]:
    path = _HOST.get("catalog_overlay_path")
    if path is None:
        return None
    return path


def service_name() -> str:
    return str(_HOST.get("service") or "permission")