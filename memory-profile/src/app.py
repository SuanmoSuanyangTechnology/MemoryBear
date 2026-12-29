"""FastAPI application factory and module composition."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from redbear_model.bindings import client as references
from redbear_model.bindings import community
from redbear_model.bindings.api import install as install_model_references

from src.bootstrap import get_settings, resolve_bootstrap_paths
from src.common.external_api import verify_external_api_contract
from src.common.observability import setup_logging
from src.common.observability.runtime_metrics import start_tracemalloc
from src.common.redis_cache import clear_redis_cache, configure_redis_cache
from src.config import ProfileSettings
from src.core.composition import flush_read_side_effects
from src.error_handlers import register_error_handlers
from src.i18n import LanguageMiddleware, clear_i18n, configure_i18n
from src.middleware.auth import (
    MemoryAuthConfig,
    MemoryAuthMiddleware,
    load_gateway_auth,
)
from src.middleware.metrics import HttpMetricsMiddleware
from src.middleware.request_logging import RequestLoggingMiddleware
from src.middleware.trace import TraceIdMiddleware
from src.modules import router as modules_router
from src.modules.emotion_analytics import admin_router as emotion_analytics_admin_router
from src.modules.episodic_memory.routes import admin_router as episodic_memory_admin_router
from src.modules.mcp import create_memory_mcp
from src.runtime import ProfileRuntime
from src.storage.bootstrap import ensure_storage_indexes

logger = logging.getLogger(__name__)


def create_app(
    settings: ProfileSettings | None = None,
    runtime: ProfileRuntime | None = None,
) -> FastAPI:
    """Build the application without connecting to external infrastructure."""

    resolved_settings = settings or get_settings()
    setup_logging(resolved_settings)
    start_tracemalloc(resolved_settings)
    process_runtime = runtime or ProfileRuntime(resolved_settings)
    configure_redis_cache(process_runtime.redis.client)
    configure_i18n(
        locales_dir=resolved_settings.i18n_locales_dir,
        default_language=resolved_settings.i18n_default_language,
        fallback_language=resolved_settings.i18n_fallback_language,
        supported_languages=resolved_settings.i18n_language_list,
    )

    auth_config = MemoryAuthConfig(
        auth_mode=resolved_settings.memory_auth_mode,
        service_name=resolved_settings.memory_auth_service_name,
        public_paths=frozenset(
            {
                "/internal/v1/health/live",
                "/internal/v1/health/ready",
                "/internal/v1/health/metrics",
            }
        ),
        kill_switch_file=resolved_settings.memory_auth_kill_switch_file or None,
        jwks_url=resolved_settings.memory_auth_jwks_url or None,
        redis=process_runtime.redis.client,
        acl_rules_key=resolved_settings.acl_rules_key_name,
        acl_rules_changed_channel=resolved_settings.acl_rules_changed_channel_name,
    )
    # Built once here so the middleware and the lifespan share the same handler
    # (the lifespan owns its ACL rule-refresh task).
    gateway_auth = (
        load_gateway_auth(auth_config) if resolved_settings.memory_auth_mode == "gateway" else None
    )

    mcp_route, mcp_lifespan = create_memory_mcp(process_runtime)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        await references.activate(app.state.reference_host)
        # A failed refresh start degrades hot reload only; channel-1 auth keeps
        # the rules loaded so far, so startup must not be blocked by it.
        if gateway_auth is not None and hasattr(gateway_auth, "start"):
            try:
                await gateway_auth.start()
            except Exception:
                logger.exception("memory gateway auth refresh start failed")
        if resolved_settings.storage_index_bootstrap:
            # Host parity (api ``main.py``): confirm/upgrade the search indexes at
            # boot. Never fatal — an unreachable cluster must not block serving.
            await ensure_storage_indexes(process_runtime)
        try:
            async with mcp_lifespan(app):
                yield
        finally:
            # Stop the subscription task before the redis pool closes.
            if gateway_auth is not None and hasattr(gateway_auth, "aclose"):
                await gateway_auth.aclose()
            # Detached display-card writes are the read path's only non-awaited
            # work: drain them while the PostgreSQL pool is still open.
            await flush_read_side_effects()
            clear_redis_cache()
            clear_i18n()
            await process_runtime.aclose()

    application = FastAPI(
        title=resolved_settings.service_name,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    application.state.settings = resolved_settings
    application.state.runtime = process_runtime
    application.state.http_metrics = process_runtime.http_metrics

    # Starlette executes the last registered middleware first. With access
    # logging enabled the resulting order is:
    # RequestLogging -> TraceId -> Language -> Metrics -> MemoryAuth -> routing.
    # Trace must sit outside Auth so authentication rejections always carry an
    # X-Trace-Id; Metrics must sit outside Auth so rejected requests are counted.
    application.add_middleware(
        MemoryAuthMiddleware,
        config=auth_config,
        gateway_auth=gateway_auth,
    )
    application.add_middleware(
        HttpMetricsMiddleware,
        metrics=process_runtime.http_metrics,
    )
    # Resolve the language before authentication so auth failures are localized too.
    application.add_middleware(LanguageMiddleware)
    application.add_middleware(TraceIdMiddleware)
    if resolved_settings.access_log_enabled:
        application.add_middleware(RequestLoggingMiddleware)

    application.router.routes.append(mcp_route)
    reference_host = (
        community.load(
            "memory", mode=resolved_settings.deployment_mode,
            root=resolve_bootstrap_paths().repository_root,
        )
        if resolved_settings.memory_auth_mode == "direct" else None
    )
    install_model_references(
        application, "memory", lambda request: request.app.state.runtime.postgres.session(),
        host=reference_host,
    )
    application.include_router(modules_router)
    # The management face arrives with its /api prefix preserved by the gateway, so
    # its codes and denominators are decided by the route, not by a caller value.
    application.include_router(emotion_analytics_admin_router)
    application.include_router(episodic_memory_admin_router)
    # 权限声明启动对账：本服务挂出的编码必须能在目录里解析，对不上拒绝启动。
    from src.permission_runtime import validate_route_declarations

    permission_problems = validate_route_declarations(application)
    if permission_problems:
        detail = "\n".join(f"  - {item}" for item in permission_problems)
        raise RuntimeError(f"权限依赖声明与权限目录不一致，拒绝启动：\n{detail}")
    # Public (API-key reachable) endpoints are an external contract: compare
    # their request parameters with the committed snapshot once, at startup.
    verify_external_api_contract(modules_router.routes)
    register_error_handlers(application)
    return application
