"""Adapter-owned async SQLAlchemy engine and short session contexts."""

from __future__ import annotations

import threading
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from .config import AgentRuntimeSettings


class DatabaseManager:
    """Lazily own the async engine for one process."""

    def __init__(self, settings: AgentRuntimeSettings) -> None:
        self._settings = settings
        self._engine: AsyncEngine | None = None
        self._session_factory: async_sessionmaker[AsyncSession] | None = None
        self._lock = threading.RLock()

    def _get_engine(self) -> AsyncEngine:
        with self._lock:
            if self._engine is None:
                self._engine = create_async_engine(
                    self._settings.database_url_async,
                    pool_size=self._settings.agent_runtime_db_pool_size,
                    max_overflow=self._settings.agent_runtime_db_max_overflow,
                    pool_pre_ping=self._settings.agent_runtime_db_pool_pre_ping,
                    pool_recycle=self._settings.agent_runtime_db_pool_recycle,
                    pool_timeout=self._settings.agent_runtime_db_pool_timeout,
                    connect_args={
                        "server_settings": {
                            "timezone": "UTC",
                            "statement_timeout": str(
                                self._settings.agent_runtime_db_statement_timeout_ms
                            ),
                        }
                    },
                )
            return self._engine

    def _get_session_factory(self) -> async_sessionmaker[AsyncSession]:
        with self._lock:
            if self._session_factory is None:
                self._session_factory = async_sessionmaker(
                    bind=self._get_engine(),
                    class_=AsyncSession,
                    autoflush=False,
                    expire_on_commit=False,
                )
            return self._session_factory

    @asynccontextmanager
    async def async_session(self) -> AsyncIterator[AsyncSession]:
        async with self._get_session_factory()() as session:
            try:
                yield session
            except Exception:
                await session.rollback()
                raise
            finally:
                if session.in_transaction():
                    await session.rollback()

    async def ping(self) -> bool:
        async with self._get_engine().connect() as connection:
            result = await connection.execute(text("SELECT 1"))
            return result.scalar_one() == 1

    async def aclose(self) -> None:
        with self._lock:
            engine = self._engine
            self._engine = None
            self._session_factory = None
        if engine is not None:
            await engine.dispose()
