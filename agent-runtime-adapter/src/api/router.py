"""Internal API router composition."""

from __future__ import annotations

from fastapi import APIRouter

from .routes.app_chat import router as app_chat_router
from .routes.facade import router as facade_router
from .routes.health import router as health_router
from .routes.mcp_bridge import router as mcp_bridge_router
from .routes.models import router as models_router
from .routes.sessions import router as sessions_router

internal_v1_router = APIRouter(prefix="/internal/v1")
internal_v1_router.include_router(health_router)
internal_v1_router.include_router(sessions_router)
internal_v1_router.include_router(app_chat_router)
internal_v1_router.include_router(mcp_bridge_router)
internal_v1_router.include_router(models_router)
internal_v1_router.include_router(facade_router, prefix="/model")

__all__ = ["internal_v1_router"]
