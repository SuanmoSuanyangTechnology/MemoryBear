"""FastAPI application entrypoint for the application service."""

from __future__ import annotations

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from observability_core.middleware import TraceIdMiddleware
from observability_core.p0 import install_p0
from observability_core.request_logging import RequestLoggingFastAPI
from redbear_model.bindings import client as references
from redbear_model.bindings import community
from redbear_model.bindings.api import install as install_model_references

from .bootstrap import resolve_bootstrap_paths
from .permission_runtime import _validate_permission_routes, configure_permission_runtime

# 权限装配必须先于路由模块 import：路由装饰期就要拿到身份与数据库依赖。
configure_permission_runtime()

from .api.error_handlers import register_error_handlers
from .api.router import internal_v1_router, mount_registered_routers
from .api.schemas.response_schema import ApiResponse
from .assembly import assemble_process
from .auth import AppAuthConfig, AppAuthMiddleware, _load_gateway_auth
from .config import AppServiceSettings
from .grpc.server import build_grpc_server
from .i18n import LanguageContextMiddleware
from .integrations.knowledge.runtime import (
    close_knowledge_integration,
    initialize_knowledge_integration,
)
from .integrations.sandbox.runtime import (
    close_sandbox_integration,
    initialize_sandbox_integration,
)
from .runtime import ProcessRuntime
from .services.batch_persist_queue import BatchPersistQueue
from .workflow.nodes.http_client import close_http_client, init_http_client

logger = logging.getLogger(__name__)

_LEGACY_ERROR_RESPONSES = {
    status_code: {
        "model": ApiResponse,
        "description": "Legacy-compatible error response",
    }
    for status_code in (400, 401, 404, 409, 422, 500)
}


def _seed_categories(runtime: ProcessRuntime) -> None:
    """启动时补齐 `app_categories`（幂等，缺哪行补哪行）。

    `seed_categories` 走同步 Session，所以由 lifespan 用 `asyncio.to_thread` 调用，
    不阻塞事件循环。分类缺失只会让发布接口的分类校验失败，不该阻断启动，因此这里
    兜底吞掉异常（`seed_categories` 内部已记录具体原因）。
    """
    from .services.category_service import seed_categories

    try:
        with runtime.database.sync_session() as session:
            seed_categories(session)
    except Exception:
        logger.exception("分类字典灌数失败，发布接口的分类校验可能全部不通过")


def create_app(settings: AppServiceSettings | None = None) -> FastAPI:
    """Construct the internal API without connecting to dependencies."""

    assembled = assemble_process(settings)
    service_settings = assembled.settings
    runtime = assembled.runtime

    app_auth_config = AppAuthConfig(
        auth_mode=service_settings.application_service_auth_mode,
        service_name=service_settings.application_service_internal_name,
        jwks_url=service_settings.application_service_jwks_url,
        redis=runtime.redis.client,
        acl_rules_key=service_settings.acl_rules_key_name,
        acl_rules_changed_channel=service_settings.acl_rules_changed_channel_name,
    )
    gateway_auth = None
    if app_auth_config.auth_mode == "gateway":
        try:
            # Built once here so the middleware and the lifespan share the same
            # handler (the lifespan owns its rule-refresh task).
            gateway_auth = _load_gateway_auth(app_auth_config)
        except RuntimeError:
            # Misconfiguration (private package missing): the forced
            # build_middleware_stack() below re-raises through the middleware's
            # lazy fallback, so app construction still fails loudly.
            logger.exception("gateway auth handler unavailable")

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        await references.activate(application.state.reference_host)
        try:
            problems = await asyncio.to_thread(
                _validate_permission_routes, application, runtime.database
            )
            if problems:
                raise RuntimeError("应用服务权限对账失败：\n" + "\n".join(problems))
        except Exception:
            await runtime.aclose()
            raise

        # Built here, not in create_app: grpc.aio requires a running event loop,
        # and create_app() runs at module import before uvicorn starts the loop.
        grpc_server = build_grpc_server(
            service_settings,
            auth_config=app_auth_config,
            gateway=gateway_auth,
        )
        logger.info("Application service started: %s", service_settings.safe_summary())
        # A failed refresh start degrades hot reload only; auth keeps the rules
        # loaded so far, so startup must not be blocked by it.
        if gateway_auth is not None:
            try:
                await gateway_auth.start()
            except Exception:
                logger.exception("gateway auth refresh start failed")
            # 预热 JWKS 缓存：重启后的进程首个请求不应依赖 identity 可用；
            # 拉取失败不阻断启动，首个请求会重试并返回可重试的 503。
            if hasattr(gateway_auth, "prefetch_jwks"):
                await gateway_auth.prefetch_jwks()
        # Workflow nodes (code / http_request) resolve this client lazily, so it
        # must exist before serving traffic.
        await init_http_client()
        # Knowledge retriever selection is process-level: the workflow node and
        # draft runs resolve it lazily, so it must exist before serving traffic.
        await initialize_knowledge_integration()
        # The sandbox service client pool is process-level too. Rule selection is
        # explicit: present only when ENABLE_SANDBOX_SERVICE=true and the base URL
        # / token validate, so an enabled-but-misconfigured deployment fails
        # startup instead of failing each tool call.
        await initialize_sandbox_integration()
        # 分类字典灌数：`app_categories` 为空时发布接口的分类校验会把所有 code
        # 判成不存在。迁移只在升级那一刻跑一次，库从别处恢复就会是空表，所以每次
        # 启动幂等补一次（`ON CONFLICT DO NOTHING`，缺哪行补哪行，不覆盖运营改动）。
        # 走线程执行，避免同步 DB 调用阻塞事件循环。
        await asyncio.to_thread(_seed_categories, runtime)
        # Post-stream persistence runs in the background; enqueue calls degrade
        # to sync writes while the queue is down, so this is not fail-closed.
        await BatchPersistQueue.start()
        if grpc_server is not None:
            await grpc_server.start()
        runtime.readiness.start()
        try:
            yield
        finally:
            await runtime.readiness.aclose()
            if grpc_server is not None:
                await grpc_server.stop(grace_s=service_settings.grpc_shutdown_grace_s)
            if gateway_auth is not None:
                await gateway_auth.aclose()
            # Drain queued persistence before the database engine is disposed.
            await BatchPersistQueue.flush()
            await BatchPersistQueue.stop()
            await close_http_client()
            await close_knowledge_integration()
            await close_sandbox_integration()
            await application.state.runtime.aclose()
            logger.info("Application service stopped")

    application = RequestLoggingFastAPI(
        title="MemoryBear Application Service",
        description="Internal MemoryBear application service API",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        responses=_LEGACY_ERROR_RESPONSES,
        lifespan=lifespan,
        request_logging_service="application-service",
        request_logging_identity_fields=(
            ("actor_id", "X-App-Actor-ID"),
            ("tenant_id", "X-App-Tenant-ID"),
            ("workspace_id", "X-App-Workspace-ID"),
        ),
    )
    application.state.runtime = runtime
    application.add_middleware(TraceIdMiddleware)
    # Auth runs before routing (later registrations sit further out): a request
    # without internal credentials is rejected with 401 before business handling.
    application.add_middleware(
        AppAuthMiddleware,
        app_auth=app_auth_config,
        gateway=gateway_auth,
    )
    # Locale resolution is outermost: even auth-phase 401 responses carry the
    # correct Content-Language (auth resolves the lang header internally).
    application.add_middleware(LanguageContextMiddleware)
    # Enterprise-only surfaces (community market write entry, whole-package
    # approve orchestration). Community builds register nothing → no routes.
    mount_registered_routers()
    install_model_references(
        application, "application",
        lambda request: request.app.state.runtime.database.async_session(),
        host=community.load(
            "application", mode=service_settings.deployment_mode,
            root=resolve_bootstrap_paths().repository_root,
        ) if service_settings.application_service_auth_mode == "direct" else None,
    )
    application.include_router(internal_v1_router)

    async def readiness() -> bool:
        return application.state.runtime.readiness.is_ready

    install_p0(application, service_name="application-service", readiness=readiness)
    register_error_handlers(application)

    # The stack is normally built on the first request; build it here so a
    # gateway-mode handler assembly failure (missing enterprise-extensions
    # package) surfaces at startup instead of becoming a per-request 500.
    application.middleware_stack = application.build_middleware_stack()

    return application


app = create_app()
