"""MemoryBear 权限公共包（两版共用，随 core 开源）。

    挂到路由上 → 解析角色 → 取授权 → 按菜单/页签/按钮判定 → 拒绝成 403

包内含六表 ORM（model）、唯一数据库授权来源（providers.DatabaseGrantsProvider）、
幂等播种（seed）与判定/对账（enforcement）。版本差异只在播种输入：
社区 identity-service 启动时用包内 catalog/base.json 建表播种；企业宿主
用自己的完整 menu_catalog.json（含平台段）播种。配置接口出入参、授权保存
配置面与投影实现留在企业服务内（premium/ops/notification 薄壳 re-export）。

宿主必须在导入路由之前 `runtime.configure(...)` 注入身份与数据库依赖，
并 `providers.configure_provider(DatabaseGrantsProvider())`。
"""

from __future__ import annotations

from typing import Any

from .constants import (  # noqa: F401
    ROLE_SCOPE_PLATFORM,
    ROLE_SCOPE_TENANT,
    SCOPE_BUSINESS,
    SCOPE_PLATFORM,
    SCOPE_TENANT,
    TENANT_MENU_SCOPES,
    TENANT_ROLE_PRESETS,
    TENANT_ROLE_SPACE_ADMIN,
    TENANT_ROLE_SPACE_MEMBER,
    TENANT_ROLE_TENANT_ADMIN,
)
from .runtime import configure, host, reset  # noqa: F401

__all__ = [
    "ROLE_SCOPE_PLATFORM",
    "ROLE_SCOPE_TENANT",
    "SCOPE_BUSINESS",
    "SCOPE_PLATFORM",
    "SCOPE_TENANT",
    "TENANT_MENU_SCOPES",
    "TENANT_ROLE_PRESETS",
    "TENANT_ROLE_SPACE_ADMIN",
    "TENANT_ROLE_SPACE_MEMBER",
    "TENANT_ROLE_TENANT_ADMIN",
    "configure",
    "host",
    "reset",
]


def __getattr__(name: str) -> Any:
    """子模块按需导入，包根不在 import 期读目录或建闭包。"""

    import importlib

    if name in {"catalog", "enforcement", "grants", "model", "presets", "providers", "seed"}:
        return importlib.import_module(f".{name}", __name__)
    raise AttributeError(name)