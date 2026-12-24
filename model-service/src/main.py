"""FastAPI application entrypoint for the model service."""

from __future__ import annotations

import asyncio
import contextlib
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

from pydantic import SecretStr

if TYPE_CHECKING:
    from .services.billing_worker import BillingWorker
    from .services.platform_inference import PlatformInference

from fastapi import FastAPI
from observability_core.logging import setup_logging
from observability_core.middleware import TraceIdMiddleware
from observability_core.request_logging import RequestLoggingFastAPI
from redbear_model.bindings.api import install as install_model_references

from .api.error_handlers import register_error_handlers
from .api.router import internal_v1_router
from .api.schemas.response_schema import ApiResponse
from .auth import ModelAuthConfig, ModelAuthMiddleware, _load_gateway_auth
from .bootstrap import get_settings
from .config import ModelServiceSettings, configure_settings
from .grpc.server import build_grpc_server
from .i18n import LanguageContextMiddleware, load_catalogs
from .i18n import configure as configure_i18n
from .infrastructure import redis as infrastructure_redis
from .runtime import ProcessRuntime
from .sensitive import SensitiveDataFilter

logger = logging.getLogger(__name__)

_LEGACY_ERROR_RESPONSES = {
    status_code: {
        "model": ApiResponse,
        "description": "Legacy-compatible error response",
    }
    for status_code in (400, 401, 404, 409, 422, 500)
}


def _sync_seed_models(runtime: ProcessRuntime, settings: ModelServiceSettings) -> None:
    """启动期 YAML 种子同步（M7 D-M7-5：服务=唯一写者）。

    同步 Session 仅在启动路径一次性使用（此刻无并发请求，阻塞可接受）；同步失败
    只告警不阻断启动（口径同宿主 lifespan，YAML 种子缺同步不阻塞服务可用）。
    """
    if not settings.model_load_seed:
        logger.info("预定义模型加载已禁用 (LOAD_MODEL=false)")
        return

    from .services.model_loader import load_models

    logger.info("开始加载预定义模型...")
    try:
        with runtime.database.sync_session() as session:
            result = load_models(session, silent=True)
        logger.info(
            "预定义模型加载完成: 成功%s个, 跳过%s个, 失败%s个, 缓存刷新失败=%s",
            result["success"],
            result["skipped"],
            result["failed"],
            result["cache_refresh_failed"],
        )
    except Exception as exc:
        logger.warning("加载预定义模型时出错: %s", exc)


def create_app(
    settings: ModelServiceSettings | None = None,
    *,
    billing_worker: BillingWorker | None = None,
    platform: PlatformInference | None = None,
) -> FastAPI:
    """平台推理由运行时关闭，扣款任务仅在宿主的 billing_client 上下文中运行。"""
    if billing_worker is not None:
        callbacks = (getattr(billing_worker, name, None) for name in ('run', 'price', 'deduct'))
        leases = getattr(billing_worker, 'leases', None)
        if not all(map(callable, callbacks)) or not all(
            callable(getattr(leases, name, None)) for name in ('claim', 'renew', 'mark_settled')
        ):
            raise ValueError('Incomplete billing worker configuration')

    load_catalogs()
    service_settings = settings or get_settings()
    key_file = service_settings.model_service_issuer_private_key_file
    if key_file and service_settings.ops_service_base_url and billing_worker is None and platform is None:
        # Application construction precedes both the HTTP and gRPC runtime clients.
        try:
            pem = Path(key_file).read_text(encoding='utf-8-sig').strip()
            if not pem or not pem.isascii():
                raise ValueError
        except (OSError, ValueError):
            raise RuntimeError('Cannot load MODEL_SERVICE_ISSUER_PRIVATE_KEY_FILE') from None
        service_settings = service_settings.model_copy(update={
            'model_service_issuer_private_key': SecretStr(pem),
        })
    setup_logging(
        service_name="model-service",
        level=service_settings.model_service_log_level,
        log_format=service_settings.model_service_log_format,
    )
    from .services.invoke_diagnostics import install_sdk_failure_logging

    install_sdk_failure_logging()
    SensitiveDataFilter.configure(service_settings)
    configure_i18n(service_settings.i18n_default_language)
    configure_settings(service_settings)
    runtime = ProcessRuntime(service_settings)
    runtime.model_runtime.platform = platform
    # 迁入模块（channel_service / usage_publisher / redis_cache）经进程 runtime 取连接
    infrastructure_redis.configure(runtime.redis)

    model_auth_config = ModelAuthConfig(
        auth_mode=service_settings.model_service_auth_mode,
        ops_public_key_file=service_settings.ops_service_issuer_public_key_file,
        ops_kid=service_settings.ops_service_issuer_kid,
        service_name=service_settings.model_service_internal_name,
        jwks_url=service_settings.model_service_jwks_url,
        redis=runtime.redis.client,
        acl_rules_key=service_settings.acl_rules_key_name,
        acl_rules_changed_channel=service_settings.acl_rules_changed_channel_name,
    )
    gateway_auth = None
    if model_auth_config.auth_mode == "gateway":
        try:
            # Built once here so the middleware and the lifespan share the same
            # handler (the lifespan owns its rule-refresh task).
            gateway_auth = _load_gateway_auth(model_auth_config)
        except RuntimeError:
            # Misconfiguration (private package missing): the forced
            # build_middleware_stack() below re-raises through the middleware's
            # lazy fallback, so app construction still fails loudly.
            logger.exception("gateway auth handler unavailable")

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        from .services.channel_registry import run_channel_invalidation_listener
        from .services.usage_consumer import run_usage_consumer

        # Built here so HTTP and gRPC share one enterprise auth handler; the
        # lifespan owns its refresh task. A missing package raises during
        # construction (same fail-closed outcome as the HTTP middleware stack).
        grpc_server = build_grpc_server(
            service_settings,
            runtime=application.state.runtime,
            auth_config=model_auth_config,
            gateway=gateway_auth,
        )
        logger.info("Model service started: %s", service_settings.safe_summary())
        _sync_seed_models(application.state.runtime, service_settings)
        # A failed refresh start degrades hot reload only; channel-1 auth keeps
        # the rules loaded so far, so startup must not be blocked by it.
        if gateway_auth is not None and hasattr(gateway_auth, "start"):
            try:
                await gateway_auth.start()
            except Exception:
                logger.exception("gateway auth refresh start failed")
        # 预热 JWKS 缓存：重启后的进程首个请求不应依赖 identity 可用；
        # 拉取失败不阻断启动，首个请求会重试并返回可重试的 503。
        if gateway_auth is not None and hasattr(gateway_auth, "prefetch_jwks"):
            await gateway_auth.prefetch_jwks()
        # 多副本渠道缓存失效广播：Redis 不可用时自行退避重连，不阻断启动与请求
        invalidation_listener = asyncio.create_task(run_channel_invalidation_listener())
        # 用量事件消费（承接 G5 前的宿主 beat）：同上自行退避重连
        usage_consumer = asyncio.create_task(
            run_usage_consumer(application.state.runtime.database.async_session)
        )
        tasks = [invalidation_listener, usage_consumer]
        resources = contextlib.AsyncExitStack()
        try:
            if grpc_server is not None:
                await grpc_server.start()
            worker = billing_worker
            if (worker is None and platform is None and service_settings.ops_service_base_url
                    and service_settings.model_service_issuer_private_key.get_secret_value().strip()
                    and service_settings.model_service_issuer_kid.strip()):
                from .services.billing_client import billing_client
                from .services.billing_runtime import BillingLeases, locked_quote
                from .services.billing_worker import BillingWorker as Worker

                issuer = runtime.model_runtime.platform.credit_issuer
                send = await resources.enter_async_context(
                    billing_client(service_settings.ops_service_base_url, issuer)
                )
                sessions = runtime.database._get_async_session_factory()
                worker = Worker(sessions, BillingLeases(sessions), locked_quote, deduct=send)
            if worker is not None:
                tasks.append(asyncio.create_task(worker.run(), name='billing-worker'))
                logger.info('Billing worker started')
            elif platform is not None:
                logger.info('Billing worker disabled: injected platform requires an explicit billing_worker')
            else:
                logger.info('Billing worker disabled: no configured settlement client')
            yield
        finally:
            # 先停常驻任务再关连接池：任务取消期间仍可能持有会话/连接
            for task in reversed(tasks):
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await task
            await resources.aclose()
            if grpc_server is not None:
                await grpc_server.stop(grace_s=service_settings.grpc_shutdown_grace_s)
            if gateway_auth is not None and hasattr(gateway_auth, "aclose"):
                await gateway_auth.aclose()
            await application.state.runtime.aclose()
            logger.info("Model service stopped")

    application = RequestLoggingFastAPI(
        title="MemoryBear Model Service",
        description="Internal MemoryBear model service API",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        responses=_LEGACY_ERROR_RESPONSES,
        lifespan=lifespan,
        request_logging_service="model-service",
        request_logging_identity_fields=(
            ("actor_id", "X-Model-Actor-ID"),
            ("tenant_id", "X-Model-Tenant-ID"),
            ("workspace_id", "X-Model-Workspace-ID"),
            ("source", "X-Model-Source"),
        ),
    )
    application.state.runtime = runtime
    application.add_middleware(TraceIdMiddleware)
    # 鉴权在路由前（后注册者更外层）：无内部凭据请求即 401，不落业务处理
    application.add_middleware(
        ModelAuthMiddleware,
        model_auth=model_auth_config,
        gateway=gateway_auth,
    )
    # 语言解析最外层：401 等鉴权期响应也带正确 Content-Language（鉴权内部自取 lang 头）
    application.add_middleware(LanguageContextMiddleware)
    install_model_references(
        application, "model", lambda request: request.app.state.runtime.database.async_session()
    )
    application.include_router(internal_v1_router)

    register_error_handlers(application)

    # 栈默认首请求才构建；此处显式构建，让 gateway 模式的处理器装配失败
    # （缺 enterprise-extensions 包）在启动期暴露，而不是变成运行期每请求 500。
    application.middleware_stack = application.build_middleware_stack()

    return application


app = create_app()
