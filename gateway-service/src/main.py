"""网关服务入口。

Termination + forwarding pipeline: user JWT verification (HS256 + type=access)
→ Redis user snapshot (fail-closed) → credential stripping → identity-header
injection. Enterprise gateway mode additionally signs an internal token (RS256,
TTL 120s); direct mode does not. deps are injected via app.state so tests can
replace them (ASGITransport does not trigger lifespan).
"""
import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager

import httpx
from auth_sdk.audit import AuditLogger
from auth_sdk.ratelimit import ApiKeyRateLimiter
from auth_sdk.snapshot import SnapshotReader
from auth_sdk.token import LocalTokenIssuer, TokenVerifier
from fastapi import FastAPI
from memorybear_grpc.client import ChannelPool
from observability_core.logging import setup_logging
from observability_core.middleware import TraceIdMiddleware
from observability_core.p0 import install_p0
from observability_core.request_logging import RequestLoggingMiddleware

from src import config
from src import redis as gredis
from src.enterprise_middlewares import install_enterprise_middlewares
from src.forward import Forwarder, StaticTargetResolver
from src.grpc_forward import GrpcForwarder
from src.identity_backfill import IdentityApiKeyBackfill, IdentityUserSnapshotBackfill
from src.metrics import gateway_route_table_size
from src.middleware import GatewayDeps, GatewayMiddleware
from src.route_reload import RouteFileWatcher
from src.routes import router
from src.stream_gate import StreamGate

logger = logging.getLogger(__name__)
_SHUTDOWN_STEP_TIMEOUT_S = 10.0


def build_gateway_deps() -> GatewayDeps:
    # Target routes and forwarders are built once per process. HTTP and gRPC
    # share the stream gate and the application-service circuit breaker: one
    # concurrency budget and one health signal cover the same upstream service.
    resolver = StaticTargetResolver(routes=config.settings.target_routes)
    gateway_route_table_size.set(resolver.size)
    timeout = httpx.Timeout(connect=5.0, read=30.0, write=30.0, pool=5.0)
    gate = StreamGate(config.settings.gateway_stream_max_connections)
    forwarder = Forwarder(
        client=httpx.AsyncClient(timeout=timeout),
        sse_idle_timeout=config.settings.gateway_stream_idle_timeout_s,
        gate=gate,
    )
    pool = ChannelPool(
        max_message_bytes=config.settings.grpc_max_message_bytes,
        keepalive_time_ms=config.settings.grpc_keepalive_time_ms,
        keepalive_timeout_ms=config.settings.grpc_keepalive_timeout_ms,
    )
    app.state.forwarder = forwarder
    # Keys issued before the snapshot pipeline have no Redis entry; lazily
    # rebuild them from identity. Without a verify URL, a miss stays a 401.
    backfill = None
    if config.settings.IDENTITY_API_KEY_VERIFY_URL:
        backfill = IdentityApiKeyBackfill(
            config.settings.IDENTITY_API_KEY_VERIFY_URL,
            timeout_ms=config.settings.IDENTITY_API_KEY_VERIFY_TIMEOUT_MS)
    app.state.identity_api_key_backfill = backfill
    # User snapshots rebuild from identity's DB-authoritative endpoint when
    # Redis misses or fails (decision C, 2026-12-08; supersedes decision #14
    # "no user backfill"). Shed by a concurrency cap under Redis-wide outages.
    user_backfill = None
    if config.settings.IDENTITY_USER_SNAPSHOT_URL:
        user_backfill = IdentityUserSnapshotBackfill(
            config.settings.IDENTITY_USER_SNAPSHOT_URL,
            timeout_ms=config.settings.IDENTITY_USER_SNAPSHOT_TIMEOUT_MS,
            max_concurrent=config.settings.IDENTITY_USER_SNAPSHOT_MAX_CONCURRENT)
    app.state.identity_user_snapshot_backfill = user_backfill
    app.state.grpc_pool = pool
    app.state.grpc_forwarder = GrpcForwarder(
        pool=pool,
        gate=gate,
        circuit=forwarder.circuit_for("application-service"),
        default_protocol=config.settings.app_chat_protocol,
        default_target=config.settings.application_service_grpc_target,
        deadline_s=config.settings.gateway_grpc_deadline_s,
        heartbeat_s=config.settings.gateway_stream_heartbeat_s,
        idle_timeout_s=config.settings.gateway_stream_idle_timeout_s,
    )
    return GatewayDeps(
        verifier=TokenVerifier(secret=config.settings.SECRET_KEY),
        # 用户快照 miss/Redis 读失败 → identity 回源（决策 C）；回源未配置或失败 →
        # SnapshotUnavailable → 503 可重试（不再伪装成 401 触发前端登出风暴）
        reader=SnapshotReader(gredis.redis, backfill=user_backfill,
                              api_key_backfill=backfill,
                              api_key_miss_ttl=config.settings.API_KEY_MISS_CACHE_TTL_SECONDS,
                              backfill_cooldown_s=config.settings.identity_backfill_cooldown_s,
                              timeout_ms=config.settings.REDIS_CMD_TIMEOUT_MS),
        issuer=LocalTokenIssuer(private_key=config.settings.INTERNAL_ISSUER_PRIVATE_KEY,
                                kid=config.settings.INTERNAL_ISSUER_KID,
                                ttl=config.settings.INTERNAL_TOKEN_TTL,
                                leeway=config.settings.INTERNAL_TOKEN_LEEWAY),
        limiter=ApiKeyRateLimiter(gredis.redis),
        audit=AuditLogger(gredis.redis, stream_key=config.settings.audit_stream_key_name,
                          timeout_ms=config.settings.REDIS_CMD_TIMEOUT_MS,
                          maxlen=config.settings.AUDIT_STREAM_MAXLEN),
        resolver=resolver)


def get_deps():
    return app.state.gateway_deps


@asynccontextmanager
async def lifespan(app: FastAPI):
    await gredis.init_redis()
    watcher = None
    try:
        app.state.gateway_deps = build_gateway_deps()
        route_file = config.active_routes_file()
        if route_file is not None:
            watcher = RouteFileWatcher(
                path=route_file,
                resolver=app.state.gateway_deps.resolver,
                loader=config.read_target_routes_file,
                interval_s=config.settings.route_reload_interval_s,
            )
            app.state.route_watcher = watcher
            watcher.start()
        yield
    finally:
        cleanup_steps: list[tuple[str, Callable[[], Awaitable[object]], float]] = []
        if watcher is not None:
            cleanup_steps.append(("route_watcher.stop", watcher.stop, _SHUTDOWN_STEP_TIMEOUT_S))
        backfill = getattr(app.state, "identity_api_key_backfill", None)
        if backfill is not None:
            cleanup_steps.append(
                ("identity_api_key_backfill.aclose", backfill.aclose, _SHUTDOWN_STEP_TIMEOUT_S)
            )
        user_backfill = getattr(app.state, "identity_user_snapshot_backfill", None)
        if user_backfill is not None:
            cleanup_steps.append(
                ("identity_user_snapshot_backfill.aclose", user_backfill.aclose,
                 _SHUTDOWN_STEP_TIMEOUT_S)
            )
        forwarder = getattr(app.state, "forwarder", None)
        if forwarder is not None:
            cleanup_steps.append(("forwarder.aclose", forwarder.aclose, _SHUTDOWN_STEP_TIMEOUT_S))
        pool = getattr(app.state, "grpc_pool", None)
        if pool is not None:
            grace_s = config.settings.grpc_shutdown_grace_s
            cleanup_steps.append((
                "grpc_pool.aclose",
                lambda: pool.aclose(grace_s=grace_s),
                grace_s + _SHUTDOWN_STEP_TIMEOUT_S,
            ))
        cleanup_steps.append(("close_redis", gredis.close_redis, _SHUTDOWN_STEP_TIMEOUT_S))

        cancelled: asyncio.CancelledError | None = None
        first_error: BaseException | None = None
        for name, step, timeout_s in cleanup_steps:
            try:
                await asyncio.wait_for(step(), timeout=timeout_s)
            except asyncio.CancelledError as exc:
                if cancelled is None:
                    cancelled = exc
            except TimeoutError as exc:
                logger.warning(
                    "gateway shutdown step timed out: step=%s timeout_s=%.2f",
                    name,
                    timeout_s,
                )
                if first_error is None:
                    first_error = exc
            except BaseException as exc:
                if first_error is None:
                    first_error = exc
        if cancelled is not None:
            raise cancelled
        if first_error is not None:
            raise first_error

setup_logging(
    service_name="gateway-service",
    otel=True,
    level=config.settings.gateway_log_level,
    log_format=config.settings.gateway_log_format,
)

app = FastAPI(title="gateway-service", lifespan=lifespan)


async def _ready() -> bool:
    if getattr(app.state, "gateway_deps", None) is None or gredis.redis is None:
        return False
    return bool(await gredis.redis.ping())


app.add_middleware(GatewayMiddleware, deps_getter=get_deps)
# Enterprise build: CORS (outermost) -> License -> GatewayMiddleware.
# Community build: enterprise_ext is absent and this is a no-op.
install_enterprise_middlewares(app)
# Trace registered last = outermost: every request carries a trace id, and
# RequestLoggingMiddleware sits directly inside it so completion records see it.
app.add_middleware(RequestLoggingMiddleware, service_name="gateway-service")
app.add_middleware(TraceIdMiddleware)
# Measure middleware rejections too, and register probes before the catch-all.
install_p0(app, service_name="gateway-service", readiness=_ready)
app.include_router(router)
