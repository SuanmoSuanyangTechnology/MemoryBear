"""身份与计费服务入口。

职责：① 用户/API key 快照组装（供网关读取）；② 内部 token RS256 单一注入密钥加载与部署驱动替换 +
JWKS 发布（SDK 验签权威）；③ ACL 规则维护与下发 Redis；④ 审计队列消费落库
audit_logs；⑤ 快照失效通知订阅 + 定时校正（补偿老单体埋点丢失的失效事件）。

分层：controllers（路由）/ services（业务与后台循环）/ schemas（序列化）/
models（只读模型）/ repositories（DB 访问）；config/db/redis/keys 为顶层基础设施。
"""
import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI
from observability_core.logging import setup_logging
from observability_core.middleware import TraceIdMiddleware
from observability_core.p0 import install_p0
from sqlalchemy import text
from observability_core.request_logging import RequestLoggingMiddleware
from redbear_model.bindings import client as references
from redbear_model.bindings import community
from redbear_model.bindings.api import install as install_model_references

from src import db
from src import redis as iredis
from src.config import settings
from src.permission_runtime import bootstrap_permission_catalog, configure_permission_runtime

# 权限装配必须先于任何路由模块 import：路由装饰期就要拿到身份与数据库依赖。
configure_permission_runtime()

from src.controllers import (
    acl,
    api_key_verify,
    billing_token,
    jwks,
    sso_provisioning,
    tenant_admins,
    user_snapshot,
)
from src.controllers.router import api_router
from src.error_handlers import register_error_handlers
from src.i18n import LanguageContextMiddleware, load_catalogs
from src.i18n import configure as configure_i18n
from src.sensitive import SensitiveDataFilter
from src.services import (
    acl_publisher,
    audit_consumer,
    notify,
    reconcile,
    retention,
    schema_check,
    workspace_switch_recovery,
)
from src.permission_runtime import validate_route_declarations
from src.services.enterprise import register_identity_plugins

logger = logging.getLogger(__name__)

load_catalogs()
configure_i18n(settings.I18N_DEFAULT_LANGUAGE)
SensitiveDataFilter.configure(settings)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    await references.activate(app.state.reference_host)
    await db.init_db()
    db.init_sync_db()
    # 本服务是权限表建表+播种的单一 owner：create_all 只补缺失六表，
    # 按包内 base.json 幂等播种；已部署企业库全部跳过，运营授权不覆盖。
    bootstrap_permission_catalog()
    # 权限声明对账：Provider 要查库对目录，必须在同步引擎就绪后
    # 拿真实 Session 跑（import 期没有库连接）；有问题拒绝启动，不留到线上 403。
    with db.get_db_context() as permission_db:
        _permission_problems = validate_route_declarations(app, permission_db)
    if _permission_problems:
        raise RuntimeError(
            "权限声明对账失败，拒绝启动：\n" + "\n".join(_permission_problems)
        )
    # 只读表契约校验（受控复制保障）：core 改列名/删列时启动即 fail-fast
    async with db.get_async_db_context() as session:
        await schema_check.assert_readonly_schema(session)
    await iredis.init_redis()
    # Redis 重建/换实例后若无人走过 ACL CRUD，acl:rules:<DB_NAME> 会持续缺失，
    # 消费端停在 deny-all；启动时全量下发一次（失败只记日志，不阻塞启动）
    await acl_publisher.publish_rules_on_startup()
    # 自有表（acl_rules/audit_logs）由 alembic 迁移链管理（migrations/），部署时 upgrade head
    # 密钥为注入模式（决策 #15，K8s Secret 管理、不轮换）；
    # key_loader 在 controllers/jwks.py 模块级就位
    notify_task = asyncio.create_task(notify.supervised_subscribe(iredis.redis))
    audit_task = asyncio.create_task(audit_consumer.audit_loop())
    reconcile_task = asyncio.create_task(reconcile.reconcile_loop())
    retention_task = asyncio.create_task(retention.retention_loop())
    # 一次性自愈：上一进程若在"写完模型列、未登记重算任务"之间崩溃，重启后补登记
    switch_recovery_task = asyncio.create_task(
        asyncio.to_thread(workspace_switch_recovery.replay_pending_switches)
    )
    yield
    background_tasks = (
        notify_task,
        audit_task,
        reconcile_task,
        retention_task,
        switch_recovery_task,
    )
    for t in background_tasks:
        t.cancel()
    await asyncio.gather(*background_tasks, return_exceptions=True)
    iredis.close_sync_redis()
    await iredis.close_redis()
    db.close_sync_db()
    await db.close_db()


setup_logging(
    service_name="identity-service",
    otel=True,
    level=settings.LOG_LEVEL,
    log_format=settings.LOG_FORMAT,
)

app = FastAPI(title="identity-service", lifespan=lifespan)

# Enterprise policy hooks (login anomaly / quota alert / SSO permissions).
# Community builds have no enterprise_ext package: nothing is registered and
# alert reporting degrades to a no-op.
register_identity_plugins()
app.add_middleware(RequestLoggingMiddleware, service_name="identity-service")
app.add_middleware(TraceIdMiddleware)
app.add_middleware(LanguageContextMiddleware)
install_model_references(
    app, "identity", lambda _: db.get_async_db_context(),
    host=community.load("identity", root=Path(__file__).resolve().parent.parent.parent),
)
app.include_router(jwks.router)
app.include_router(billing_token.router)
app.include_router(user_snapshot.router)
app.include_router(api_key_verify.router)
app.include_router(acl.router)
app.include_router(tenant_admins.router)
app.include_router(sso_provisioning.router)
app.include_router(api_router, prefix="/api")
register_error_handlers(app)

# 权限声明对账在 lifespan 里执行（见上）：企业形态要查库，import 期没有连接。


@app.get("/healthz")
async def healthz():
    # K8s probe：不依赖 Redis/DB，外部依赖故障不影响 liveness 判定
    return {"status": "ok"}


async def _ready() -> bool:
    if db.engine is None or iredis.redis is None:
        return False

    async def database() -> bool:
        async with db.engine.connect() as conn:
            return await conn.scalar(text("SELECT 1")) == 1

    async with asyncio.TaskGroup() as checks:
        postgres = checks.create_task(database())
        cache = checks.create_task(iredis.redis.ping())
    return postgres.result() and bool(cache.result())


install_p0(app, service_name="identity-service", readiness=_ready)
