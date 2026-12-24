"""model-service standalone migration chain.

- target_metadata carries ServiceBase.metadata; include_object admits the model
  tables owned by this service and excludes frozen host entities in
  HOST_OWNED_TABLES (tenants).
- version_table = alembic_version_model: coexists with the monolith chain
  (alembic_version) in the same database without overwriting it
- `import src.models` registers the model-domain tables and the tenants FK anchor
  (anchor serves FK resolution only, excluded by include_object)
- sync engine (psycopg): migrations are operational actions, no async needed
"""

from logging.config import fileConfig

from alembic import context
from alembic.util import CommandError
from sqlalchemy import create_engine, pool, text

import src.models  # noqa: F401  注册模型域表 + FK 锚点
from src.bootstrap import get_settings
from src.models.base import HOST_OWNED_TABLES, ServiceBase

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = ServiceBase.metadata
VERSION_TABLE = "alembic_version_model"


def include_object(obj, name, type_, reflected, compare_to):
    """Compare only tables this chain owns; other chains' tables are never judged for drop.

    Shares the database with the monolith chain. Without filtering, autogenerate
    would emit drop_table for host-owned tables it does not manage (tenants, apps,
    ...).
    """
    if type_ == "table":
        return name in ServiceBase.metadata.tables and name not in HOST_OWNED_TABLES
    return True


def _configure(**kwargs) -> None:
    context.configure(
        target_metadata=target_metadata,
        version_table=VERSION_TABLE,
        include_object=include_object,
        **kwargs,
    )


def _tenant_options() -> dict[str, str]:
    options = context.get_x_argument(as_dictionary=True)
    if not options.keys() & {"custom_model", "tenant_id", "evidence", "readers", "preview_version"}:
        return {}
    # 租户操作可以重复执行，不能顺带变更模型库版本。
    command = getattr(config.cmd_opts, "cmd", None)
    if (
        "custom_model" not in options
        or context.is_offline_mode()
        or not command
        or command[0].__name__ != "upgrade"
        or config.cmd_opts.revision != "head"
        or len(options) != len(context.get_x_argument())
    ):
        raise CommandError("租户操作仅支持在线 -x custom_model=... upgrade head，参数不能重复")
    return options


def run_migrations_offline() -> None:
    _tenant_options()
    _configure(
        url=get_settings().database_url_sync,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    engine = create_engine(
        get_settings().database_url_sync,
        poolclass=pool.NullPool,
        hide_parameters=True,
        connect_args={"options": "-c timezone=UTC"},
    )
    try:
        with engine.connect() as connection:
            _configure(connection=connection)
            with context.begin_transaction():
                options = _tenant_options()
                if not options:
                    context.run_migrations()
                    return
                if not context.get_context().get_current_heads():
                    raise CommandError("请先单独升级模型库")
                versions = connection.scalars(
                    text("SELECT version_num FROM alembic_version_model FOR SHARE")
                ).all()
                if versions != [context.script.get_current_head()]:
                    raise CommandError("请先单独升级模型库到 head")
                # 版本行只用于阻止并发降级。租户切换独立提交后，各读端才能回读并确认。
                revision = context.script.get_revision("34d61a8b129f")
                revision.module.run_tenant_change(engine, options)
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
