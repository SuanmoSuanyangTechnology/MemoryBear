"""与表结构无关的常量：归属、角色作用域、预设角色编码、平台内置角色码。"""

# ─── 菜单归属 ───────────────────────────────────────────────────────────
SCOPE_PLATFORM = "platform"
SCOPE_BUSINESS = "business"
SCOPE_TENANT = "tenant"
TENANT_MENU_SCOPES = (SCOPE_BUSINESS, SCOPE_TENANT)
CONFIGURABLE_MENU_SCOPES = (SCOPE_TENANT, SCOPE_PLATFORM)
ALL_MENU_SCOPES = (SCOPE_PLATFORM, SCOPE_BUSINESS, SCOPE_TENANT)

# ─── 角色作用域 ─────────────────────────────────────────────────────────
ROLE_SCOPE_PLATFORM = "platform"
ROLE_SCOPE_TENANT = "tenant"

# ─── 租户预设角色编码（租户侧不开放自定义角色）──────────────────────────
TENANT_ROLE_TENANT_ADMIN = "tenant_admin"
TENANT_ROLE_SPACE_ADMIN = "space_admin"
TENANT_ROLE_SPACE_MEMBER = "space_member"
TENANT_ROLE_PRESETS = (
    TENANT_ROLE_TENANT_ADMIN,
    TENANT_ROLE_SPACE_ADMIN,
    TENANT_ROLE_SPACE_MEMBER,
)

# ─── 平台内置角色编码（播种时按这两条授予平台目录）──────────────────────
ROLE_CODE_PLATFORM_ADMIN = "platform_admin"
ROLE_CODE_OPERATIONS_SPECIALIST = "operations_specialist"

# ─── 租户菜单空间层级 ───────────────────────────────────────────────────
SPACE_OUTSIDE = "outside"
SPACE_INSIDE = "inside"
SPACE_LEVELS = (SPACE_OUTSIDE, SPACE_INSIDE)

# ─── 授权目标层级 ───────────────────────────────────────────────────────
GRANT_TARGET_MENU = "menu"
GRANT_TARGET_TAB = "tab"
GRANT_TARGET_ACTION = "action"