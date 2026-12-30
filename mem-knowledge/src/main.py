"""FastAPI application entrypoint for the knowledge service."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

from fastapi import FastAPI
from observability_core.logging import setup_logging
from observability_core.middleware import TraceIdMiddleware
from observability_core.request_logging import RequestLoggingFastAPI
from redbear_model.bindings import client as references
from redbear_model.bindings import community
from redbear_model.bindings.api import install as install_model_references

from .api.error_handlers import register_error_handlers
from .api.router import internal_v1_router, internal_v2_router
from .api.schemas.common import ApiResponse
from .application.bootstrap import get_settings, resolve_bootstrap_paths
from .application.config import KnowledgeSettings
from .application.runtime import ProcessRuntime
from .errors.i18n import load_catalogs
from .infrastructure.database.migrations import upgrade_database_on_startup

logger = logging.getLogger(__name__)

_LEGACY_ERROR_RESPONSES = {
    status_code: {
        "model": ApiResponse[Any],
        "description": "Legacy-compatible error response",
    }
    for status_code in (400, 404, 409, 500)
}


def create_app(settings: KnowledgeSettings | None = None) -> FastAPI:
    """Construct the internal API without connecting to dependencies."""

    load_catalogs()
    service_settings = settings or get_settings()
    setup_logging(
        service_name="mem-knowledge",
        level=service_settings.kb_log_level,
        log_format=service_settings.kb_log_format,
    )
    runtime = ProcessRuntime(service_settings)
    from .api.auth import KbAuthConfig, KbAuthMiddleware, _load_gateway_auth
    from .grpc.server import build_grpc_server

    kb_auth_config = KbAuthConfig(
        auth_mode=service_settings.kb_auth_mode,
        service_name=service_settings.kb_service_name,
        kill_switch_file=service_settings.kb_kill_switch_file,
        jwks_url=service_settings.kb_jwks_url,
        redis=runtime.redis.client,
        acl_rules_key=service_settings.acl_rules_key_name,
        acl_rules_changed_channel=service_settings.acl_rules_changed_channel_name,
    )
    gateway_auth = None
    if kb_auth_config.auth_mode == "gateway":
        try:
            # Built once here so the middleware and the lifespan share the same
            # handler (the lifespan owns its rule-refresh task).
            gateway_auth = _load_gateway_auth(kb_auth_config)
        except RuntimeError:
            # Misconfiguration (private package missing): keep the documented
            # fail-closed timing — the middleware's lazy fallback raises per
            # request instead of blocking app construction.
            logger.exception("gateway auth handler unavailable; requests will fail closed")

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        await references.activate(application.state.reference_host)
        # Built here, not in create_app: grpc.aio requires a running event loop,
        # and create_app() runs at module import before uvicorn starts the loop.
        grpc_server = build_grpc_server(
            service_settings,
            runtime,
            auth_config=kb_auth_config,
            gateway=gateway_auth,
        )
        # A failed refresh start degrades hot reload only; channel-1 auth keeps
        # the rules loaded so far, so startup must not be blocked by it.
        if gateway_auth is not None and hasattr(gateway_auth, "start"):
            try:
                await gateway_auth.start()
            except Exception:
                logger.exception("gateway auth refresh start failed")
        try:
            await upgrade_database_on_startup(runtime)
            if grpc_server is not None:
                await grpc_server.start()
            logger.info(
                "Knowledge service started: %s",
                service_settings.safe_summary(),
            )
            yield
        finally:
            # Stop accepting RPCs before the runtime closes its resources.
            if grpc_server is not None:
                await grpc_server.stop(grace_s=service_settings.grpc_shutdown_grace_s)
            # Stop the subscription task before the redis pool closes.
            if gateway_auth is not None and hasattr(gateway_auth, "aclose"):
                await gateway_auth.aclose()
            await application.state.runtime.aclose()
            logger.info("Knowledge service stopped")

    application = RequestLoggingFastAPI(
        title="MemoryBear Knowledge Service",
        description="Internal MemoryBear knowledge service API",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        responses=_LEGACY_ERROR_RESPONSES,
        lifespan=lifespan,
        request_logging_service="mem-knowledge",
        request_logging_identity_fields=(
            ("actor_id", "X-KB-Actor-ID"),
            ("tenant_id", "X-KB-Tenant-ID"),
            ("workspace_id", "X-KB-Workspace-ID"),
            ("source", "X-KB-Source"),
        ),
    )
    application.state.runtime = runtime
    application.add_middleware(TraceIdMiddleware)
    # 鉴权最外层（后注册者最外层）：无凭据请求在路由前即 401
    application.add_middleware(
        KbAuthMiddleware,
        kb_auth=kb_auth_config,
        gateway=gateway_auth,
    )
    install_model_references(
        application, "knowledge",
        lambda request: request.app.state.runtime.database.async_session(),
        host=community.load(
            "knowledge", mode=service_settings.deployment_mode,
            root=resolve_bootstrap_paths().repository_root,
        ) if service_settings.kb_auth_mode == "direct" else None,
    )
    application.include_router(internal_v1_router)
    application.include_router(internal_v2_router)

    register_error_handlers(application)

    return application


app = create_app()
