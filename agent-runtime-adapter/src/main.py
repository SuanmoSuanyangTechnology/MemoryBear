"""FastAPI application entrypoint for the agent runtime adapter."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles
from observability_core.logging import setup_logging
from observability_core.middleware import TraceIdMiddleware
from observability_core.request_logging import RequestLoggingFastAPI

from .api.error_handlers import register_error_handlers
from .api.router import internal_v1_router
from .api.schemas.response_schema import ApiResponse
from .auth import AgentRuntimeAuthConfig, AgentRuntimeAuthMiddleware
from .bootstrap import get_settings
from .config import AgentRuntimeSettings, configure_settings
from .i18n import configure as configure_i18n
from .runtime import ProcessRuntime

logger = logging.getLogger(__name__)

_LEGACY_ERROR_RESPONSES = {
    status_code: {
        "model": ApiResponse,
        "description": "Legacy-compatible error response",
    }
    for status_code in (400, 401, 404, 409, 422, 500)
}

_STATIC_ROOT = Path(__file__).resolve().parent / "static" / "verify-ui"


@asynccontextmanager
async def _lifespan(application: FastAPI) -> AsyncIterator[None]:
    runtime: ProcessRuntime = application.state.runtime
    logger.info(
        "Agent runtime adapter started: %s", runtime.settings.safe_summary()
    )
    try:
        yield
    finally:
        await runtime.aclose()
        logger.info("Agent runtime adapter stopped")


def create_app(settings: AgentRuntimeSettings | None = None) -> FastAPI:
    """Construct the internal API without connecting to dependencies."""

    service_settings = settings or get_settings()
    setup_logging(
        service_name="agent-runtime-adapter",
        level=service_settings.agent_runtime_log_level,
        log_format=service_settings.agent_runtime_log_format,
    )
    configure_i18n(service_settings.i18n_default_language)
    configure_settings(service_settings)
    runtime = ProcessRuntime(service_settings)

    auth_config = AgentRuntimeAuthConfig(
        auth_mode=service_settings.agent_runtime_auth_mode,
        expected_aud=service_settings.agent_runtime_internal_aud,
        jwks_url=service_settings.agent_runtime_jwks_url,
    )

    application = RequestLoggingFastAPI(
        title="MemoryBear Agent Runtime Adapter",
        description=(
            "Workbench session binding and OpenAI-compatible model facade "
            "in front of dsh-remote-runtime"
        ),
        version="0.5.8",
        docs_url=None,
        redoc_url=None,
        responses=_LEGACY_ERROR_RESPONSES,
        lifespan=_lifespan,
        request_logging_service="agent-runtime-adapter",
        request_logging_identity_fields=(
            ("user_id", "X-User-Id"),
            ("tenant_id", "X-Tenant-Id"),
            ("workspace_id", "X-Workspace-Id"),
        ),
    )
    application.state.runtime = runtime
    application.add_middleware(TraceIdMiddleware)
    # Auth wraps the router: unauthenticated callers never reach a handler.
    application.add_middleware(AgentRuntimeAuthMiddleware, config=auth_config)
    application.include_router(internal_v1_router)
    register_error_handlers(application)
    if service_settings.agent_runtime_dev_ui_enabled:
        application.mount(
            "/ui", StaticFiles(directory=_STATIC_ROOT, html=True), name="verify-ui"
        )
        logger.info("Verification UI mounted at /ui")

    # The stack otherwise builds on first request; build it now so gateway-mode
    # misconfiguration (missing JWKS URL) fails at startup, not per request.
    application.middleware_stack = application.build_middleware_stack()
    return application


app = create_app()

__all__ = ["app", "create_app"]
