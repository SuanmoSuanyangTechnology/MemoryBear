"""Process-level runtime: owns the shared clients for one adapter process."""

from __future__ import annotations

from .config import AgentRuntimeSettings
from .db import DatabaseManager
from .services.app_service_client import AppServiceClient
from .services.app_session_service import AppSessionService
from .services.engine_client import EngineClient
from .services.facade_service import ModelServiceClient
from .services.mcp_bridge_service import McpBridgeService
from .services.session_service import SessionService


class ProcessRuntime:
    def __init__(self, settings: AgentRuntimeSettings) -> None:
        self.settings = settings
        self.database = DatabaseManager(settings)
        self.engine = EngineClient(settings)
        self.models = ModelServiceClient(settings)
        self.apps = AppServiceClient(settings)
        self.sessions = SessionService(settings, self.database, self.engine, self.models)
        self.app_sessions = AppSessionService(
            settings, self.database, self.apps, self.models, self.sessions
        )
        self.sessions.attach_provider(self.app_sessions)
        self.mcp_bridge = McpBridgeService(settings, self.database, self.apps)

    async def aclose(self) -> None:
        await self.sessions.aclose()
        await self.engine.aclose()
        await self.models.aclose()
        await self.apps.aclose()
        await self.database.aclose()


__all__ = ["ProcessRuntime"]
