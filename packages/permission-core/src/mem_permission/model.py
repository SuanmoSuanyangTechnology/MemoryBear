"""六张权限表的 ORM（两版共用，随 core 开源）。

对应 PRD《用户、角色、权限与菜单体系》V2.0 第 2/3/4/6/8 节与
《租户端菜单配置 PRD》第 5/6/11 节。

四层结构：

    分组（按租户 / 平台分侧） → 菜单 → 页签（可选） → 按钮

菜单编码 `归属.路由标识` 是授权、审计、页签、按钮和页面注册的共同引用键，
创建后不随路由或名称变化。角色授权表按 role_key 引用：
平台角色用 PlatformRole.code（企业侧），租户三种预设角色用固定编码。

表挂在包内独立的 Base 上，不混进宿主业务 Base：
- 社区：identity-service 单一 owner 启动时 create_all 建表（本地）或走迁移；
- 企业：表已由既有迁移建好，本模块只作映射，create_all 幂等跳过。
"""
from __future__ import annotations

import uuid
from datetime import datetime, timezone

from sqlalchemy import (
    BigInteger,
    Boolean,
    Column,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy import JSON
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import DeclarativeBase, relationship

# PostgreSQL 用 JSONB（与既有迁移一致）；SQLite 降级成 JSON，仅供本地单测建表。
# server_default 用裸字面量 '[]'：PG 会把 unknown 字面量隐式转成 jsonb（与既有
# 迁移的 '[]'::jsonb 同值），SQLite 也能直接建表；::jsonb 转型在 SQLite 会报
# unrecognized token。
_JSONB = JSONB().with_variant(JSON(), "sqlite")
_JSON_EMPTY_ARRAY = text("'[]'")

from .constants import (  # noqa: F401  历史调用方从 model 取常量，保持可导入
    ALL_MENU_SCOPES,
    CONFIGURABLE_MENU_SCOPES,
    GRANT_TARGET_ACTION,
    GRANT_TARGET_MENU,
    GRANT_TARGET_TAB,
    ROLE_SCOPE_PLATFORM,
    ROLE_SCOPE_TENANT,
    SCOPE_BUSINESS,
    SCOPE_PLATFORM,
    SCOPE_TENANT,
    SPACE_INSIDE,
    SPACE_LEVELS,
    SPACE_OUTSIDE,
    TENANT_MENU_SCOPES,
    TENANT_ROLE_PRESETS,
    TENANT_ROLE_SPACE_ADMIN,
    TENANT_ROLE_SPACE_MEMBER,
    TENANT_ROLE_TENANT_ADMIN,
)


def utcnow_naive() -> datetime:
    """DB 存 naive UTC，与宿主 datetime_utils 同语义。"""
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Base(DeclarativeBase):
    """权限表独立 Base：宿主 create_all(业务 Base) 不会顺手建这六张表。"""


class PermissionMenuGroup(Base):
    """菜单分组（配置页按租户 / 平台分侧维护）"""
    __tablename__ = "permission_menu_groups"
    __table_args__ = (
        # 租户端名称唯一性收到「归属 + 空间层级」内；平台端（space_level 为空）
        # 仍需按归属唯一。PostgreSQL 把 NULL 视为互不相等，一条联合唯一约束
        # 挡不住平台端重名，必须拆成两条部分唯一索引。
        Index(
            "uq_permission_menu_groups_scope_name",
            "scope",
            "name",
            unique=True,
            postgresql_where=text("space_level IS NULL"),
        ),
        Index(
            "uq_permission_menu_groups_scope_space_name",
            "scope",
            "space_level",
            "name",
            unique=True,
            postgresql_where=text("space_level IS NOT NULL"),
        ),
        Index("ix_permission_menu_groups_scope_sort", "scope", "sort"),
        Index("ix_permission_menu_groups_scope_space", "scope", "space_level"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    scope = Column(String(16), nullable=False, comment="归属：tenant / platform；business 为存量租户菜单编码")
    space_level = Column(
        String(16),
        nullable=True,
        comment="空间层级：outside（空间外）/ inside（空间内）；仅租户端分组有值，平台为空",
    )
    name = Column(String(20), nullable=False, comment="分组名称，同归属内唯一")
    name_en = Column(String(40), nullable=False, comment="英文名称")
    description = Column(String(40), nullable=False, comment="描述，配置页目录内展示")
    sort = Column(Integer, nullable=False, default=0, server_default="0", comment="排序 0-9999")

    created_at = Column(DateTime, default=utcnow_naive, nullable=False)
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive, nullable=False)

    def __repr__(self):
        return f"<PermissionMenuGroup(scope='{self.scope}', name='{self.name}')>"


class PermissionMenu(Base):
    """菜单

    一级菜单即权限树的一级节点。菜单配置按租户 / 平台分侧维护；
    租户侧兼容存量 business 编码，租户端侧边栏仍合并 business / tenant。
    """
    __tablename__ = "permission_menus"
    __table_args__ = (
        UniqueConstraint("code", name="uq_permission_menus_code"),
        Index("ix_permission_menus_scope_sort", "scope", "sort"),
        Index("ix_permission_menus_group_id", "group_id"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    code = Column(String(128), nullable=False, comment="菜单编码 归属.路由标识，稳定不可变")
    scope = Column(String(16), nullable=False, comment="归属：platform / business / tenant")
    space_level = Column(
        String(16),
        nullable=True,
        comment="空间层级：outside（进入空间前）/ inside（进入空间后）；仅租户端菜单有值，平台为空",
    )
    name = Column(String(20), nullable=False, comment="菜单名称，同归属内唯一")
    name_en = Column(String(40), nullable=False, comment="英文名称")

    group_id = Column(
        UUID(as_uuid=True),
        ForeignKey("permission_menu_groups.id", ondelete="SET NULL"),
        nullable=True,
        comment="所属分组，可空表示未分组",
    )
    path = Column(String(255), nullable=True, comment="菜单路由")
    icon = Column(String(255), nullable=True, comment="菜单图标")
    active_icon = Column(String(255), nullable=True, comment="选中图标")
    sort = Column(Integer, nullable=False, default=0, server_default="0", comment="排序 0-9999")

    is_active = Column(
        Boolean, nullable=False, default=True, server_default=text("true"), comment="是否启用（停用后不可访问）"
    )
    is_hidden = Column(
        Boolean, nullable=False, default=False, server_default=text("false"),
        comment="是否隐藏（只影响侧边栏，不替代授权）",
    )
    is_deprecated = Column(
        Boolean, nullable=False, default=False, server_default=text("false"),
        comment="是否已废弃（角色权限树标注，现有授权保留）",
    )
    is_personal = Column(
        Boolean, nullable=False, default=False, server_default=text("false"),
        comment="是否本人固定入口（个人信息/偏好设置，不参与角色授权）",
    )

    tabs = Column(
        _JSONB,
        nullable=False,
        default=list,
        server_default=_JSON_EMPTY_ARRAY,
        comment="页签定义 [{code,name,sort,is_active}]，随菜单一起读写，不单独建表",
    )
    former_codes = Column(
        _JSONB,
        nullable=False,
        default=list,
        server_default=_JSON_EMPTY_ARRAY,
        comment="历史编码封存：改码后旧编码进此列，永不被其它菜单复用",
    )

    created_at = Column(DateTime, default=utcnow_naive, nullable=False)
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive, nullable=False)

    group = relationship("PermissionMenuGroup", lazy="joined")
    actions = relationship(
        "PermissionAction", back_populates="menu", cascade="all, delete-orphan", order_by="PermissionAction.sort"
    )

    def __repr__(self):
        return f"<PermissionMenu(code='{self.code}', scope='{self.scope}')>"


class PermissionAction(Base):
    """按钮（动作）

    动作编码稳定不变，同一动作码可在不同菜单、页签内使用不同中文名称。
    没有权限页签的页面，按钮的 tab_code 为空，直接挂在菜单下。
    """
    __tablename__ = "permission_actions"
    __table_args__ = (
        # tab_code 为空时按 (menu_id, code) 唯一，非空时按 (menu_id, tab_code, code) 唯一；
        # PostgreSQL 的唯一约束把 NULL 视为互不相等，必须用部分唯一索引表达
        Index(
            "uq_permission_actions_menu_code_untabbed",
            "menu_id",
            "code",
            unique=True,
            postgresql_where=text("tab_code IS NULL"),
        ),
        Index(
            "uq_permission_actions_menu_tab_code",
            "menu_id",
            "tab_code",
            "code",
            unique=True,
            postgresql_where=text("tab_code IS NOT NULL"),
        ),
        Index("ix_permission_actions_menu_sort", "menu_id", "sort"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    menu_id = Column(
        UUID(as_uuid=True), ForeignKey("permission_menus.id", ondelete="CASCADE"), nullable=False
    )
    tab_code = Column(
        String(64), nullable=True,
        comment="所属页签的 code，指向 permission_menus.tabs 内的页签；为空表示按钮直接挂在菜单下",
    )
    code = Column(String(64), nullable=False, comment="动作编码，如 create / toggle_active")
    name = Column(String(50), nullable=False, comment="按钮名称，同一编码可在不同菜单显示不同名称")
    seed_name = Column(
        String(50), nullable=True,
        comment="代码侧上一次播种写入的名称，仅用于排查；名称本身每次播种都校正回目录值",
    )
    sort = Column(Integer, nullable=False, default=0, server_default="0")

    action_family = Column(String(32), nullable=True, comment="动作族，对应 PRD 第 6 节")
    group_label = Column(
        String(50), nullable=True,
        comment="纯视觉分组标题（如市场管理的应用/MCP/技能/插件/连接器），本身不带复选框",
    )
    risk_level = Column(String(16), nullable=True, comment="风险等级 low / medium / high")
    safety_class = Column(String(32), nullable=True, comment="安全分类")
    interface_status = Column(String(32), nullable=True, comment="接口状态")
    is_audited = Column(Boolean, nullable=False, default=True, server_default=text("true"), comment="是否审计")
    is_deprecated = Column(
        Boolean, nullable=False, default=False, server_default=text("false"),
        comment="动作废弃标记，已生效动作不物理删除",
    )
    is_active = Column(Boolean, nullable=False, default=True, server_default=text("true"))

    created_at = Column(DateTime, default=utcnow_naive, nullable=False)
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive, nullable=False)

    menu = relationship("PermissionMenu", back_populates="actions")

    def __repr__(self):
        return f"<PermissionAction(code='{self.code}', name='{self.name}')>"


class RolePermission(Base):
    """角色授权行

    只存「已授权」的目标，不存未授权。三层目标共用一张表：
    - 菜单授权：action_id 与 tab_code 均为空
    - 页签授权：tab_code 有值，action_id 为空
    - 按钮授权：action_id 有值（tab_code 由按钮自身的所属页签决定，冗余存一份便于查询）

    保存时由服务层归一化，保证不会出现「有按钮、无菜单／页签」的孤儿授权。
    """
    __tablename__ = "role_permissions"
    __table_args__ = (
        Index(
            "uq_role_permissions_menu",
            "role_scope",
            "role_key",
            "menu_id",
            unique=True,
            postgresql_where=text("tab_code IS NULL AND action_id IS NULL"),
        ),
        Index(
            "uq_role_permissions_tab",
            "role_scope",
            "role_key",
            "menu_id",
            "tab_code",
            unique=True,
            postgresql_where=text("tab_code IS NOT NULL AND action_id IS NULL"),
        ),
        Index(
            "uq_role_permissions_action",
            "role_scope",
            "role_key",
            "action_id",
            unique=True,
            postgresql_where=text("action_id IS NOT NULL"),
        ),
        Index("ix_role_permissions_role", "role_scope", "role_key"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    role_scope = Column(String(16), nullable=False, comment="platform / tenant")
    role_key = Column(String(64), nullable=False, comment="平台角色用 code，租户角色用预设编码")

    menu_id = Column(
        UUID(as_uuid=True), ForeignKey("permission_menus.id", ondelete="CASCADE"), nullable=False
    )
    tab_code = Column(
        String(64), nullable=True, comment="页签授权行填页签 code；菜单行与按钮行为空"
    )
    action_id = Column(
        UUID(as_uuid=True), ForeignKey("permission_actions.id", ondelete="CASCADE"), nullable=True
    )

    created_at = Column(DateTime, default=utcnow_naive, nullable=False)

    def __repr__(self):
        return (
            f"<RolePermission(role='{self.role_scope}:{self.role_key}', "
            f"menu='{self.menu_id}', tab='{self.tab_code}', action='{self.action_id}')>"
        )


class RolePermissionState(Base):
    """角色授权集合的修订状态

    每次保存 +1，作为 PRD 9.2 审计里的「角色映射修订号」，同时用于并发冲突检测
    （后提交者携带旧 revision 会被拒绝，不产生半套映射）。
    """
    __tablename__ = "role_permission_states"
    __table_args__ = (
        UniqueConstraint("role_scope", "role_key", name="uq_role_permission_states_role"),
    )

    id = Column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    role_scope = Column(String(16), nullable=False)
    role_key = Column(String(64), nullable=False)
    revision = Column(Integer, nullable=False, default=0, server_default="0", comment="角色映射修订号")
    updated_by = Column(String(100), nullable=True, comment="最后修改人标识")
    updated_at = Column(DateTime, default=utcnow_naive, onupdate=utcnow_naive, nullable=False)

    def __repr__(self):
        return f"<RolePermissionState(role='{self.role_scope}:{self.role_key}', revision={self.revision})>"


class PermissionRouteBinding(Base):
    """受控路由与权限对象的绑定投影

    生成物，不是第二份配置：启动期遍历 `app.routes` 反推声明后整表重建，人工修改
    会在下次启动被覆盖。运行期判定不读这张表——判定用的是挂在路由上的声明本身。

    按 `(service, method, path_template)` 唯一：`menu_code` 在投影时解析成本环境的
    `menu_id`，所以静态代码里不出现 UUID，库里又可供跨服务查清单、改编码前反查影响面。
    """
    __tablename__ = "permission_route_bindings"
    __table_args__ = (
        UniqueConstraint(
            "service",
            "method",
            "path_template",
            name="uq_permission_route_bindings_route",
        ),
    )

    id = Column(
        # PostgreSQL 用 bigint；SQLite 只有 INTEGER PRIMARY KEY 才自增，测试环境降级
        BigInteger().with_variant(Integer, "sqlite"),
        primary_key=True,
        autoincrement=True,
    )
    service = Column(String(64), nullable=False, comment="声明所属服务")
    method = Column(String(16), nullable=False, comment="HTTP 方法")
    path_template = Column(String(512), nullable=False, comment="路径模板，不含具体实例 ID")
    menu_id = Column(
        UUID(as_uuid=True),
        ForeignKey(
            "permission_menus.id",
            name="permission_route_bindings_menu_id_fkey",
            ondelete="CASCADE",
        ),
        nullable=False,
        comment="启动时由 menu_code 解析",
    )
    action_id = Column(
        UUID(as_uuid=True),
        ForeignKey(
            "permission_actions.id",
            name="permission_route_bindings_action_id_fkey",
            ondelete="SET NULL",
        ),
        nullable=True,
        comment="可空：只读接口没有按钮",
    )
    resource_guard = Column(
        String(64),
        nullable=False,
        server_default="none",
        comment="对象级归属守卫名；none 表示没有业务对象",
    )
    exposure = Column(
        String(16),
        nullable=False,
        server_default="platform",
        comment="platform / tenant / public / service",
    )
    caller = Column(String(255), nullable=True, comment="声明所在文件:行，便于回查")
    created_at = Column(DateTime, default=utcnow_naive, nullable=False)
    updated_at = Column(
        DateTime, default=utcnow_naive, onupdate=utcnow_naive, nullable=False
    )

    def __repr__(self):
        return (
            f"<PermissionRouteBinding(route='{self.method} {self.path_template}', "
            f"service='{self.service}', menu='{self.menu_id}')>"
        )


__all__ = [
    "Base",
    "utcnow_naive",
    "PermissionMenuGroup",
    "PermissionMenu",
    "PermissionAction",
    "PermissionRouteBinding",
    "RolePermission",
    "RolePermissionState",
]