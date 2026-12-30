"""create six shared permission tables (guarded, idempotent)

Revision ID: ee4458599887
Revises: db6239770221
Create Date: 2026-12-14 07:51:10.228248

六张共享权限表的建表迁移，identity 链是这六表的唯一迁移来源。

为什么带守卫：表可能先于本 revision 存在——企业库由根链历史迁移
（52abb317078b / 9542389465ac）建过、本地库被 create_all 建过、服务先启动被
lifespan bootstrap_permission_catalog 建过。裸 op.create_table 对这些库会抛
DuplicateTable；逐表 has_table 守卫后：
- 存量库：全部跳过建表，只把版本号记入 alembic_version_identity，零数据动作；
- 空库：真正建六表（随后由 identity 启动播种写入目录与默认授权）。

downgrade 有意为 no-op：无法区分表是本 revision 建的还是根链/create_all 建的，
drop 会毁掉共享授权数据。回退代码即可，表与数据保留。
"""
from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision = 'ee4458599887'
down_revision = 'db6239770221'
branch_labels = None
depends_on = None


def upgrade() -> None:
    inspector = sa.inspect(op.get_bind())
    existing = set(inspector.get_table_names())

    if 'permission_menu_groups' not in existing:
        op.create_table('permission_menu_groups',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('scope', sa.String(length=16), nullable=False, comment='归属：tenant / platform；business 为存量租户菜单编码'),
        sa.Column('space_level', sa.String(length=16), nullable=True, comment='空间层级：outside（空间外）/ inside（空间内）；仅租户端分组有值，平台为空'),
        sa.Column('name', sa.String(length=20), nullable=False, comment='分组名称，同归属内唯一'),
        sa.Column('name_en', sa.String(length=40), nullable=False, comment='英文名称'),
        sa.Column('description', sa.String(length=40), nullable=False, comment='描述，配置页目录内展示'),
        sa.Column('sort', sa.Integer(), server_default='0', nullable=False, comment='排序 0-9999'),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index('ix_permission_menu_groups_scope_sort', 'permission_menu_groups', ['scope', 'sort'], unique=False)
        op.create_index('ix_permission_menu_groups_scope_space', 'permission_menu_groups', ['scope', 'space_level'], unique=False)
        op.create_index('uq_permission_menu_groups_scope_name', 'permission_menu_groups', ['scope', 'name'], unique=True, postgresql_where=sa.text('space_level IS NULL'))
        op.create_index('uq_permission_menu_groups_scope_space_name', 'permission_menu_groups', ['scope', 'space_level', 'name'], unique=True, postgresql_where=sa.text('space_level IS NOT NULL'))

    if 'role_permission_states' not in existing:
        op.create_table('role_permission_states',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('role_scope', sa.String(length=16), nullable=False),
        sa.Column('role_key', sa.String(length=64), nullable=False),
        sa.Column('revision', sa.Integer(), server_default='0', nullable=False, comment='角色映射修订号'),
        sa.Column('updated_by', sa.String(length=100), nullable=True, comment='最后修改人标识'),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('role_scope', 'role_key', name='uq_role_permission_states_role')
        )

    if 'permission_menus' not in existing:
        op.create_table('permission_menus',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('code', sa.String(length=128), nullable=False, comment='菜单编码 归属.路由标识，稳定不可变'),
        sa.Column('scope', sa.String(length=16), nullable=False, comment='归属：platform / business / tenant'),
        sa.Column('space_level', sa.String(length=16), nullable=True, comment='空间层级：outside（进入空间前）/ inside（进入空间后）；仅租户端菜单有值，平台为空'),
        sa.Column('name', sa.String(length=20), nullable=False, comment='菜单名称，同归属内唯一'),
        sa.Column('name_en', sa.String(length=40), nullable=False, comment='英文名称'),
        sa.Column('group_id', sa.UUID(), nullable=True, comment='所属分组，可空表示未分组'),
        sa.Column('path', sa.String(length=255), nullable=True, comment='菜单路由'),
        sa.Column('icon', sa.String(length=255), nullable=True, comment='菜单图标'),
        sa.Column('active_icon', sa.String(length=255), nullable=True, comment='选中图标'),
        sa.Column('sort', sa.Integer(), server_default='0', nullable=False, comment='排序 0-9999'),
        sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=False, comment='是否启用（停用后不可访问）'),
        sa.Column('is_hidden', sa.Boolean(), server_default=sa.text('false'), nullable=False, comment='是否隐藏（只影响侧边栏，不替代授权）'),
        sa.Column('is_deprecated', sa.Boolean(), server_default=sa.text('false'), nullable=False, comment='是否已废弃（角色权限树标注，现有授权保留）'),
        sa.Column('is_personal', sa.Boolean(), server_default=sa.text('false'), nullable=False, comment='是否本人固定入口（个人信息/偏好设置，不参与角色授权）'),
        sa.Column('tabs', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False, comment='页签定义 [{code,name,sort,is_active}]，随菜单一起读写，不单独建表'),
        sa.Column('former_codes', postgresql.JSONB(astext_type=sa.Text()), server_default=sa.text("'[]'::jsonb"), nullable=False, comment='历史编码封存：改码后旧编码进此列，永不被其它菜单复用'),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['group_id'], ['permission_menu_groups.id'], name='permission_menus_group_id_fkey', ondelete='SET NULL'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('code', name='uq_permission_menus_code')
        )
        op.create_index('ix_permission_menus_group_id', 'permission_menus', ['group_id'], unique=False)
        op.create_index('ix_permission_menus_scope_sort', 'permission_menus', ['scope', 'sort'], unique=False)

    if 'permission_actions' not in existing:
        op.create_table('permission_actions',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('menu_id', sa.UUID(), nullable=False),
        sa.Column('tab_code', sa.String(length=64), nullable=True, comment='所属页签的 code，指向 permission_menus.tabs 内的页签；为空表示按钮直接挂在菜单下'),
        sa.Column('code', sa.String(length=64), nullable=False, comment='动作编码，如 create / toggle_active'),
        sa.Column('name', sa.String(length=50), nullable=False, comment='按钮名称，同一编码可在不同菜单显示不同名称'),
        sa.Column('seed_name', sa.String(length=50), nullable=True, comment='代码侧上一次播种写入的名称，仅用于排查；名称本身每次播种都校正回目录值'),
        sa.Column('sort', sa.Integer(), server_default='0', nullable=False),
        sa.Column('action_family', sa.String(length=32), nullable=True, comment='动作族，对应 PRD 第 6 节'),
        sa.Column('group_label', sa.String(length=50), nullable=True, comment='纯视觉分组标题（如市场管理的应用/MCP/技能/插件/连接器），本身不带复选框'),
        sa.Column('risk_level', sa.String(length=16), nullable=True, comment='风险等级 low / medium / high'),
        sa.Column('safety_class', sa.String(length=32), nullable=True, comment='安全分类'),
        sa.Column('interface_status', sa.String(length=32), nullable=True, comment='接口状态'),
        sa.Column('is_audited', sa.Boolean(), server_default=sa.text('true'), nullable=False, comment='是否审计'),
        sa.Column('is_deprecated', sa.Boolean(), server_default=sa.text('false'), nullable=False, comment='动作废弃标记，已生效动作不物理删除'),
        sa.Column('is_active', sa.Boolean(), server_default=sa.text('true'), nullable=False),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['menu_id'], ['permission_menus.id'], name='permission_actions_menu_id_fkey', ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index('ix_permission_actions_menu_sort', 'permission_actions', ['menu_id', 'sort'], unique=False)
        op.create_index('uq_permission_actions_menu_code_untabbed', 'permission_actions', ['menu_id', 'code'], unique=True, postgresql_where=sa.text('tab_code IS NULL'))
        op.create_index('uq_permission_actions_menu_tab_code', 'permission_actions', ['menu_id', 'tab_code', 'code'], unique=True, postgresql_where=sa.text('tab_code IS NOT NULL'))

    if 'permission_route_bindings' not in existing:
        op.create_table('permission_route_bindings',
        sa.Column('id', sa.BigInteger(), autoincrement=True, nullable=False),
        sa.Column('service', sa.String(length=64), nullable=False, comment='声明所属服务'),
        sa.Column('method', sa.String(length=16), nullable=False, comment='HTTP 方法'),
        sa.Column('path_template', sa.String(length=512), nullable=False, comment='路径模板，不含具体实例 ID'),
        sa.Column('menu_id', sa.UUID(), nullable=False, comment='启动时由 menu_code 解析'),
        sa.Column('action_id', sa.UUID(), nullable=True, comment='可空：只读接口没有按钮'),
        sa.Column('resource_guard', sa.String(length=64), server_default='none', nullable=False, comment='对象级归属守卫名；none 表示没有业务对象'),
        sa.Column('exposure', sa.String(length=16), server_default='platform', nullable=False, comment='platform / tenant / public / service'),
        sa.Column('caller', sa.String(length=255), nullable=True, comment='声明所在文件:行，便于回查'),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.Column('updated_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['action_id'], ['permission_actions.id'], name='permission_route_bindings_action_id_fkey', ondelete='SET NULL'),
        sa.ForeignKeyConstraint(['menu_id'], ['permission_menus.id'], name='permission_route_bindings_menu_id_fkey', ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id'),
        sa.UniqueConstraint('service', 'method', 'path_template', name='uq_permission_route_bindings_route')
        )

    if 'role_permissions' not in existing:
        op.create_table('role_permissions',
        sa.Column('id', sa.UUID(), nullable=False),
        sa.Column('role_scope', sa.String(length=16), nullable=False, comment='platform / tenant'),
        sa.Column('role_key', sa.String(length=64), nullable=False, comment='平台角色用 code，租户角色用预设编码'),
        sa.Column('menu_id', sa.UUID(), nullable=False),
        sa.Column('tab_code', sa.String(length=64), nullable=True, comment='页签授权行填页签 code；菜单行与按钮行为空'),
        sa.Column('action_id', sa.UUID(), nullable=True),
        sa.Column('created_at', sa.DateTime(), nullable=False),
        sa.ForeignKeyConstraint(['action_id'], ['permission_actions.id'], name='role_permissions_action_id_fkey', ondelete='CASCADE'),
        sa.ForeignKeyConstraint(['menu_id'], ['permission_menus.id'], name='role_permissions_menu_id_fkey', ondelete='CASCADE'),
        sa.PrimaryKeyConstraint('id')
        )
        op.create_index('ix_role_permissions_role', 'role_permissions', ['role_scope', 'role_key'], unique=False)
        op.create_index('uq_role_permissions_action', 'role_permissions', ['role_scope', 'role_key', 'action_id'], unique=True, postgresql_where=sa.text('action_id IS NOT NULL'))
        op.create_index('uq_role_permissions_menu', 'role_permissions', ['role_scope', 'role_key', 'menu_id'], unique=True, postgresql_where=sa.text('tab_code IS NULL AND action_id IS NULL'))
        op.create_index('uq_role_permissions_tab', 'role_permissions', ['role_scope', 'role_key', 'menu_id', 'tab_code'], unique=True, postgresql_where=sa.text('tab_code IS NOT NULL AND action_id IS NULL'))


def downgrade() -> None:
    # 有意 no-op：无法区分表是本 revision 建的还是根链历史迁移 / create_all /
    # 服务启动 bootstrap 建的，drop 会毁掉共享授权数据。代码回退即可，表与数据保留。
    pass