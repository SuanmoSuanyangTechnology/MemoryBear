"""identity 独立迁移链。

- target_metadata 挂 ServiceBase.metadata（acl_rules/audit_logs）+ 包内六张权限表
  （mem_permission.model.Base）：六表迁移的单一来源在本链，两版同链建表；
  只读业务映射表（users/workspaces 等）仍不在其中，autogenerate 不会碰它们
- version_table = alembic_version_identity：与老单体链（alembic_version）同一库共存互不覆盖
- 全异步：asyncpg URL，连接参数对齐 identity/db.py（UTC 时区 + 60s 语句超时）
"""
import asyncio
from logging.config import fileConfig

from alembic import context
from sqlalchemy import pool
from sqlalchemy.ext.asyncio import create_async_engine

from mem_permission.model import Base as PermissionBase

from src.config import settings
from src.models.base import ServiceBase

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# 六表定义在包内独立 Base（不继承 ServiceBase），必须显式并入；
# alembic 支持多 MetaData 列表，autogenerate 对两者一起 diff。
target_metadata = [ServiceBase.metadata, PermissionBase.metadata]
_OWNED_TABLES = set(ServiceBase.metadata.tables) | set(PermissionBase.metadata.tables)
VERSION_TABLE = "alembic_version_identity"


def include_object(obj, name, type_, reflected, compare_to):
    """autogenerate 只对比本链自有表，避免把 core/老单体表判为删除。

    本链与老单体链（alembic_version）共存于同一库，不做过滤时 autogenerate
    会把库中存在但不在 ServiceBase.metadata 的表（users/tenants/... 100+ 张）
    生成 drop_table。
    """
    if type_ == "table":
        return name in _OWNED_TABLES
    return True


def run_migrations_offline() -> None:
    context.configure(
        url=settings.DATABASE_URL,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        version_table=VERSION_TABLE,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        version_table=VERSION_TABLE,
        include_object=include_object,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = create_async_engine(
        settings.DATABASE_URL,
        poolclass=pool.NullPool,
        connect_args={"server_settings": {"timezone": "UTC", "statement_timeout": "60000"}},
    )
    async with connectable.connect() as connection:
        await connection.run_sync(do_run_migrations)
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
