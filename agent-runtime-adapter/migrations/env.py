"""agent-runtime-adapter standalone migration chain.

- Owns exactly one table (``runtime_sessions``); ``include_object`` admits only
  tables registered on this metadata so autogenerate never judges the hundreds
  of tables owned by the monolith / model-service chains sharing the database.
- ``version_table = alembic_version_agent_runtime`` coexists with
  ``alembic_version`` (monolith) and ``alembic_version_model`` without
  overwriting either.
- Sync engine (psycopg): migrations are operational actions, no async needed.
"""

from logging.config import fileConfig

from alembic import context
from sqlalchemy import create_engine, pool

import src.models  # noqa: F401  registers runtime_sessions
from src.bootstrap import get_settings
from src.models.base import Base

config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

target_metadata = Base.metadata
VERSION_TABLE = "alembic_version_agent_runtime"


def include_object(obj, name, type_, reflected, compare_to):
    if type_ == "table":
        return name in Base.metadata.tables
    return True


def _configure(**kwargs) -> None:
    context.configure(
        target_metadata=target_metadata,
        version_table=VERSION_TABLE,
        include_object=include_object,
        **kwargs,
    )


def run_migrations_offline() -> None:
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
        connect_args={"options": "-c timezone=UTC"},
    )
    try:
        with engine.connect() as connection:
            _configure(connection=connection)
            with context.begin_transaction():
                context.run_migrations()
    finally:
        engine.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
