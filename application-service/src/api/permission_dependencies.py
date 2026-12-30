"""权限鉴权依赖（薄壳）：判定逻辑在公共包，本模块只注入宿主实现。

公共包 `mem_permission.enforcement` 提供 `require_tenant_*` 工厂、判定顺序
（菜单 → 页签 → 按钮 → 对象归属）、灰度模式与统一 403 形状。本服务的宿主差异
只有两处，都在 `permission_runtime` 里：

1. 身份是网关头解析的 `Principal`，需按 actor_id 读 users 行投影成角色推导输入；
2. 对象守卫按真实 app 行判归属（共享可读、跨空间不可写）。

历史 import 路径保持不变：`from ..permission_dependencies import require_tenant_action`。
"""

from __future__ import annotations

from mem_permission.constants import ROLE_SCOPE_TENANT  # noqa: F401
from mem_permission.enforcement import (  # noqa: F401
    ENFORCEMENT_ENFORCE,
    ENFORCEMENT_OFF,
    ENFORCEMENT_SHADOW,
    EXEMPT_ATTR,
    PERMISSION_DECLARATIONS,
    PERMISSION_SPEC_ATTR,
    collect_declarations,
    exempt,
    find_unregistered_routes,
    require_tenant_action,
    require_tenant_menu,
    require_tenant_tab,
    resolve_tenant_role,
    validate_declarations,
)

from ..permission_runtime import (  # noqa: F401
    PermissionUser,
    _permission_user_from_row,
    application_read_guard,
    application_write_guard,
    configure_permission_runtime,
    get_permission_user,
    workspace_member_guard,
)

__all__ = [
    "ENFORCEMENT_ENFORCE",
    "ENFORCEMENT_OFF",
    "ENFORCEMENT_SHADOW",
    "EXEMPT_ATTR",
    "PERMISSION_DECLARATIONS",
    "PERMISSION_SPEC_ATTR",
    "PermissionUser",
    "application_read_guard",
    "application_write_guard",
    "collect_declarations",
    "configure_permission_runtime",
    "exempt",
    "find_unregistered_routes",
    "get_permission_user",
    "require_tenant_action",
    "require_tenant_menu",
    "require_tenant_tab",
    "resolve_tenant_role",
    "validate_declarations",
    "workspace_member_guard",
]