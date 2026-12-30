import asyncio
import os
import subprocess
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import uuid4

# 必须在导入任何使用 DashScope SDK 的模块之前应用补丁
import app.utils.dashscope_patch  # noqa: F401

from app.repositories.neo4j.create_indexes import create_all_indexes
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from redbear_model import ChannelSwitchExhaustedError, NoAvailableChannelError
from redbear_model.bindings import api as reference_api
from redbear_model.bindings import client as references
from redbear_model.bindings import community

# 管理端 API (JWT 认证)
from app.controllers import manager_router
from app.controllers.health_controller import health_router
# 服务端 API (API Key 认证)
from app.controllers.service import service_router
# MCP
from app.controllers.service.mcp_memory import mcp_app
from app.controllers.service.mcp_auth_middleware import MCPAuthMiddleware
from app.core.config import settings
from app.core.error_codes import BizCode, HTTP_MAPPING
from app.core.exceptions import BusinessException
from app.core.logging_config import LoggingConfig, get_logger
from app.core.response_utils import fail
from error_core.codes import (
    HTTP_STATUS_TO_BIZ_CODE,
    code_name,
    coerce_code,
    http_status_for,
    is_known_code,
)
from error_core.diagnostics import format_diagnostics
from error_core.fastapi_handlers import request_validation_detail
from error_core.knowledge import knowledge_message
from error_core.knowledge_upload import is_versioned_upload, upload_error_response
from error_core.messages import user_message
from sqlalchemy.exc import OperationalError
from app.integrations.knowledge.errors import KnowledgeClientError, KnowledgeServiceError
from app.integrations.knowledge.contracts import KnowledgeContextError
from app.integrations.knowledge.validation import (
    is_retrieval_request_validation_error,
    safe_retrieval_validation_response,
)
from app.core.models.failover import channel_error_to_business
from app.integrations.model.errors import ModelInvokeFailedError

# Initialize logging system
LoggingConfig.setup_logging()
logger = get_logger(__name__)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """使用 FastAPI lifespan 替代 on_event 处理启动/关闭事件"""
    await references.activate(app.state.reference_host)

    # 检查是否需要自动升级数据库
    if settings.DB_AUTO_UPGRADE:
        logger.info("开始自动升级数据库...")
        try:
            result = subprocess.run(
                ["alembic", "upgrade", "head"],
                capture_output=True,
                text=True,
                check=True
            )
            logger.info(f"数据库升级成功: {result.stdout}")
        except subprocess.CalledProcessError as e:
            logger.error(f"数据库升级失败: {e.stderr}")
            raise RuntimeError(f"数据库升级失败: {e.stderr}")
        except Exception as e:
            logger.error(f"运行数据库升级时出错: {str(e)}")
            raise
    else:
        logger.info("自动数据库升级已禁用 (DB_AUTO_UPGRADE=false)")

    # 分类字典灌数：`app_categories` 为空时发布接口的分类校验会把所有 code 判成
    # 不存在。迁移只在升级那一刻跑一次，而 `DB_AUTO_UPGRADE` 默认 false，所以这里
    # 每次启动幂等补一次（`ON CONFLICT DO NOTHING`，缺哪行补哪行）。
    try:
        from app.db import SessionLocal
        from app.services.category_service import seed_categories

        _db = SessionLocal()
        try:
            seed_categories(_db)
        finally:
            _db.close()
    except Exception:
        logger.exception("分类字典灌数失败，发布接口的分类校验可能全部不通过")

    # 预定义模型（模型广场种子）加载已迁至 model-service（LOAD_MODEL 由服务侧消费）
    await create_all_indexes()
    logger.info("All neo4j indexes and constraints created successfully!")

    # 预热 Neo4j 连接池：并行发起多个轻量查询，让 driver 预先建立多条连接。
    # 避免首次并发请求时只有 1 条连接可用导致 asyncio.gather 退化为串行。
    try:
        from app.repositories.neo4j.neo4j_connector import Neo4jConnector
        _warmup_connector = Neo4jConnector(shared_driver=True)
        _warmup_queries = [
            _warmup_connector.execute_query("RETURN 1 AS ping")
            for _ in range(5)
        ]
        import asyncio as _asyncio
        await _asyncio.gather(*_warmup_queries)
        logger.info("Neo4j connection pool warmup completed (5 connections)")
    except Exception as e:
        logger.warning(f"Neo4j pool warmup skipped: {e}")

    # 预热同步 Redis 连接池，避免首次请求承担建池 + PING 的冷启动开销
    try:
        from app.tasks import warmup_sync_redis_pool
        warmup_sync_redis_pool()
    except Exception as e:
        logger.warning(f"Sync Redis pool warmup skipped: {e}")

    from app.core.workflow.nodes.http_client import init_http_client
    await init_http_client()

    from app.integrations.knowledge.runtime import initialize_knowledge_integration
    await initialize_knowledge_integration()

    from app.integrations.profile.runtime import initialize_memory_profile_integration
    await initialize_memory_profile_integration()

    from app.integrations.model.runtime import initialize_model_integration
    await initialize_model_integration()

    # Start background intervention timeout scanner
    from app.services.intervention_timeout_scheduler import start as start_timeout_scanner
    start_timeout_scanner()

    # Start async log-writer consumer (single connection, bounded queue)
    from app.core.api_key_auth import start_log_consumer
    await start_log_consumer()

    from app.services.batch_persist_queue import BatchPersistQueue
    await BatchPersistQueue.start()

    # Start memory retrieval display writer (bounded queue, never blocks reads)
    from app.services.memory_retrieval_display_queue import MemoryRetrievalDisplayQueue
    await MemoryRetrievalDisplayQueue.start()

    from app.core.memory.storage.service import initialize_storage_service
    await initialize_storage_service()

    logger.info("应用程序启动完成")

    async with mcp_app.lifespan(app):
        yield
    # 应用关闭事件
    from app.core.api_key_auth import stop_log_consumer
    await stop_log_consumer()

    from app.services.intervention_timeout_scheduler import stop as stop_timeout_scanner
    stop_timeout_scanner()
    from app.core.workflow.nodes.http_client import close_http_client
    await close_http_client()
    from app.integrations.knowledge.runtime import close_knowledge_integration
    await close_knowledge_integration()
    from app.integrations.profile.runtime import close_memory_profile_integration
    await close_memory_profile_integration()
    from app.integrations.model.runtime import close_model_integration
    await close_model_integration()
    from app.services.batch_persist_queue import BatchPersistQueue
    await BatchPersistQueue.flush()
    await BatchPersistQueue.stop()

    from app.services.memory_retrieval_display_queue import MemoryRetrievalDisplayQueue
    await MemoryRetrievalDisplayQueue.flush()
    await MemoryRetrievalDisplayQueue.stop()

    from app.core.memory.storage.service import close_storage_service
    await close_storage_service()

    from app.repositories.neo4j.neo4j_connector import Neo4jConnector
    await Neo4jConnector.shutdown()
    from app.core.rag.retrieval.async_elasticsearch import AsyncElasticsearchClientProvider
    from app.core.rag.retrieval.graph_bridge import GraphRetrievalBridge
    await AsyncElasticsearchClientProvider.aclose()
    GraphRetrievalBridge.shutdown()
    logger.info("应用程序正在关闭")


app = FastAPI(
    title="MemoryBear",
    description="MemoryBear",
    version="1.0.0",
    lifespan=lifespan,
)

app.state.reference_host = community.load(
    "api", mode=settings.MODEL_DEPLOYMENT_MODE, root=Path(__file__).resolve().parent.parent.parent,
)
if app.state.reference_host is not None:
    from app.db import AsyncSessionLocal

    reference_api.install_community(app, lambda _: AsyncSessionLocal(), app.state.reference_host)
else:
    reference_api.register_errors(app)

# Enable CORS for frontend access with environment-extendable origins
default_origins = [
    settings.WEB_URL
]
allowed_origins = list({o for o in (default_origins + settings.CORS_ORIGINS) if o})

# 如果 CORS_ORIGINS 包含 "*"，则允许所有来源
if "*" in settings.CORS_ORIGINS:
    allowed_origins = ["*"]

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True if "*" not in allowed_origins else False,  # 允许所有来源时不能使用 credentials
    allow_methods=["*"],
    allow_headers=["*"],
)

# Add i18n language detection middleware
from app.i18n.middleware import LanguageMiddleware
app.add_middleware(LanguageMiddleware)

# MCP API Key 鉴权中间件（仅拦截 /mcp/* 路径）
app.add_middleware(MCPAuthMiddleware)

# Trace ID 中间件（最外层：为每个请求生成 trace_id，注入日志上下文并在响应头回传）
from app.core.trace_middleware import TraceIdMiddleware
app.add_middleware(TraceIdMiddleware)

logger.info("FastAPI应用程序启动")


@app.get("/", tags=["General"])
def read_root():
    """
    A simple health check endpoint.
    """
    logger.debug("健康检查端点被访问")
    return {"message": "FastAPI is running"}


@app.get("/healthz", include_in_schema=False)
async def healthz():
    return {"status": "ok"}


try:
    from observability_core.p0 import RequestMetrics
except ImportError:
    # Standalone monolith distributions may omit the split-service package.
    pass
else:
    app.add_middleware(RequestMetrics, service_name="memorybear-enterprise")


@app.get("/ready", include_in_schema=False)
async def readiness():
    """Return process readiness, including required remote integrations.

    Enabled knowledge and mandatory profile integrations are probed concurrently.
    A failing knowledge probe does not prevent the memory-profile probe from
    running. The HTTP response shape stays unchanged: the original
    ``{status, knowledge_mode, profile_mode}`` on success, and the original
    HTTPException 503 detail on failure.
    """

    async def _probe(name: str, check) -> tuple[str, bool]:
        try:
            return name, bool(await check())
        except Exception as exc:  # noqa: BLE001 - a readiness probe must fail closed
            logger.warning(
                "readiness probe failed: integration=%s error=%s",
                name,
                type(exc).__name__,
            )
            return name, False

    probes = []
    if settings.ENABLE_MEM_KNOWLEDGE:
        from app.integrations.knowledge.runtime import is_remote_knowledge_ready

        probes.append(("knowledge", is_remote_knowledge_ready))
    from app.integrations.profile.runtime import is_remote_memory_profile_ready

    probes.append(("memory_profile", is_remote_memory_profile_ready))

    results = dict(
        await asyncio.gather(*(_probe(name, check) for name, check in probes))
    )
    logger.debug("readiness probe results: %s", results)

    knowledge_mode = "legacy"
    if settings.ENABLE_MEM_KNOWLEDGE:
        if not results.get("knowledge"):
            raise HTTPException(status_code=503, detail="Knowledge service unavailable")
        knowledge_mode = "remote"

    if not results.get("memory_profile"):
        raise HTTPException(status_code=503, detail="Memory profile service unavailable")
    profile_mode = "remote"

    return {
        "status": "ready",
        "knowledge_mode": knowledge_mode,
        "profile_mode": profile_mode,
    }


# 生命周期事件由 lifespan 管理，无需 on_event


# 注册路由
app.include_router(health_router)

# 管理端 API (JWT 认证)
app.include_router(manager_router, prefix="/api")

# 服务端 API (API Key 认证)
app.include_router(service_router, prefix="/v1")

# MCP
app.mount("/v1/mcp", mcp_app)

logger.info("所有路由已注册完成")

# Import additional exception types for specific handling
from app.core.exceptions import (
    ValidationException,
    ResourceNotFoundException,
    PermissionDeniedException,
    AuthenticationException,
    AuthorizationException,
    FileUploadException,
    RateLimitException
)
from app.core.sensitive_filter import SensitiveDataFilter
import traceback

# Import i18n exception support
from app.i18n.exceptions import I18nException, get_current_locale
from app.i18n.service import get_translation_service
from pydantic import ValidationError as PydanticValidationError


def _upload_rejection(
    request: Request,
    exc: Exception,
    status: int,
    *,
    code: int | None = None,
    headers: dict | None = None,
    validation_errors: list[dict] | None = None,
) -> JSONResponse:
    trace_id = getattr(request.state, "trace_id", None) or uuid4().hex
    cause = code_name(code) if code is not None else type(exc).__name__
    logger.warning(
        "知识库新版上传请求失败 path=%s status=%s cause=%s trace_id=%s",
        request.url.path, status, cause, trace_id,
        exc_info=exc if status >= 500 else None,
    )
    return upload_error_response(
        request, status, cause=cause, trace_id=trace_id, code=code,
        headers=headers, validation_errors=validation_errors,
    )


# 处理验证异常
@app.exception_handler(ValidationException)
async def validation_exception_handler(request: Request, exc: ValidationException):
    """处理验证异常"""
    if is_versioned_upload(request):
        return _upload_rejection(request, exc, 422, code=BizCode.VALIDATION_FAILED)
    # 过滤敏感信息
    filtered_message, filtered_context = SensitiveDataFilter.filter_message(exc.message, exc.context)

    logger.warning(
        f"Validation error: {filtered_message}",
        extra={
            "path": request.url.path,
            "method": request.method,
            "context": filtered_context,
            "error_code": exc.code.value if isinstance(exc.code, BizCode) else exc.code,
            "cause": str(exc.cause) if exc.cause else None
        },
        exc_info=exc.cause is not None
    )
    biz_code = exc.code if isinstance(exc.code, BizCode) else BizCode.VALIDATION_FAILED
    status_code = HTTP_MAPPING.get(biz_code, 400)
    return JSONResponse(
        status_code=status_code,
        content=fail(code=biz_code.value, msg=filtered_message, error=filtered_message)
    )


# 处理 i18n 异常（国际化异常）
@app.exception_handler(I18nException)
async def i18n_exception_handler(request: Request, exc: I18nException):
    """
    处理国际化异常
    
    I18nException 已经自动翻译了错误消息，直接返回即可
    """
    if is_versioned_upload(request):
        detail = exc.detail if isinstance(exc.detail, dict) else {}
        return _upload_rejection(
            request, exc, exc.status_code, code=coerce_code(detail.get("code")), headers=exc.headers,
        )
    # 获取当前语言
    language = getattr(request.state, "language", settings.I18N_DEFAULT_LANGUAGE)
    
    # 获取异常详情（已经包含翻译后的消息）
    detail = exc.detail
    
    # 过滤敏感信息
    if isinstance(detail, dict):
        filtered_message = SensitiveDataFilter.filter_string(detail.get("message", ""))
        filtered_detail = {
            **detail,
            "message": filtered_message
        }
    else:
        filtered_detail = SensitiveDataFilter.filter_string(str(detail))
    
    logger.warning(
        f"I18n exception: {exc.error_key}",
        extra={
            "path": request.url.path,
            "method": request.method,
            "error_code": exc.error_code,
            "error_key": exc.error_key,
            "language": language,
            "status_code": exc.status_code,
            "params": exc.params
        }
    )
    
    return JSONResponse(
        status_code=exc.status_code,
        content={
            "success": False,
            **filtered_detail
        },
        headers=exc.headers
    )


# 处理 Pydantic 验证错误（国际化支持）
@app.exception_handler(RequestValidationError)
async def request_validation_error_handler(
    request: Request,
    exc: RequestValidationError,
):
    if is_versioned_upload(request):
        return _upload_rejection(request, exc, 422, validation_errors=exc.errors())
    if is_retrieval_request_validation_error(request.url.path, exc.errors()):
        logger.warning(
            "Knowledge retrieval request validation failed path=%s method=%s",
            request.url.path,
            request.method,
        )
        return safe_retrieval_validation_response(request, exc.errors())
    # 请求体/参数校验失败统一走响应体（状态码保持 422）
    detail = request_validation_detail(exc.errors())
    language = getattr(request.state, "language", settings.I18N_DEFAULT_LANGUAGE)
    message = get_translation_service().translate(
        "errors.common.validation_failed", language
    )
    return JSONResponse(
        status_code=422,
        content=fail(
            code=BizCode.VALIDATION_FAILED.value,
            msg=message,
            error=format_diagnostics(
                trace_id=getattr(request.state, "trace_id", None),
                detail=detail,
            ),
        ),
    )


@app.exception_handler(PydanticValidationError)
async def pydantic_validation_exception_handler(request: Request, exc: PydanticValidationError):
    """
    处理 Pydantic 验证错误，支持国际化
    """
    if is_versioned_upload(request):
        return _upload_rejection(request, exc, 422, validation_errors=exc.errors())
    # 获取当前语言
    language = getattr(request.state, "language", settings.I18N_DEFAULT_LANGUAGE)
    
    # 获取翻译服务
    translation_service = get_translation_service()
    
    # 翻译验证错误消息
    errors = []
    for error in exc.errors():
        field = ".".join(str(loc) for loc in error["loc"])
        error_type = error["type"]
        
        # 尝试翻译错误消息
        if error_type == "value_error.missing":
            message = translation_service.translate(
                "errors.validation.missing_field",
                language,
                field=field
            )
        elif error_type == "value_error.any_str.max_length":
            message = translation_service.translate(
                "errors.validation.field_too_long",
                language,
                field=field
            )
        elif error_type == "value_error.any_str.min_length":
            message = translation_service.translate(
                "errors.validation.field_too_short",
                language,
                field=field
            )
        else:
            # 使用通用验证错误消息
            message = translation_service.translate(
                "errors.validation.invalid_field",
                language,
                field=field
            )
        
        errors.append({
            "field": field,
            "message": message,
            "type": error_type
        })
    
    # 翻译主错误消息
    main_message = translation_service.translate(
        "errors.common.validation_failed",
        language
    )
    detail = "; ".join(
        f"{item['field']}: {item['message']}" for item in errors
    ) or main_message

    logger.warning(
        f"Pydantic validation error: {len(errors)} errors",
        extra={
            "path": request.url.path,
            "method": request.method,
            "language": language,
            "errors": errors
        }
    )

    content = {
        **fail(
            code=BizCode.VALIDATION_FAILED.value,
            msg=main_message,
            error=format_diagnostics(
                trace_id=getattr(request.state, "trace_id", None),
                detail=detail,
            ),
        ),
        "success": False,
        "error_code": "VALIDATION_FAILED",
        "message": main_message,
        "errors": errors,
    }
    return JSONResponse(status_code=422, content=content)


# 处理资源不存在异常
@app.exception_handler(ResourceNotFoundException)
async def not_found_exception_handler(request: Request, exc: ResourceNotFoundException):
    """处理资源不存在异常"""
    if is_versioned_upload(request):
        return _upload_rejection(request, exc, 404)
    # 过滤敏感信息
    filtered_message, filtered_context = SensitiveDataFilter.filter_message(exc.message, exc.context)

    logger.info(
        f"Resource not found: {filtered_message}",
        extra={
            "path": request.url.path,
            "method": request.method,
            "context": filtered_context,
            "error_code": exc.code.value if isinstance(exc.code, BizCode) else exc.code,
            "cause": str(exc.cause) if exc.cause else None
        }
    )
    biz_code = exc.code if isinstance(exc.code, BizCode) else BizCode.FILE_NOT_FOUND
    status_code = HTTP_MAPPING.get(biz_code, 404)
    return JSONResponse(
        status_code=status_code,
        content=fail(code=biz_code.value, msg=filtered_message, error=filtered_message)
    )


# 处理权限拒绝异常
@app.exception_handler(PermissionDeniedException)
async def permission_denied_handler(request: Request, exc: PermissionDeniedException):
    """处理权限拒绝异常"""
    if is_versioned_upload(request):
        return _upload_rejection(request, exc, 403)
    # 过滤敏感信息
    filtered_message, filtered_context = SensitiveDataFilter.filter_message(exc.message, exc.context)

    logger.warning(
        f"Permission denied: {filtered_message}",
        extra={
            "path": request.url.path,
            "method": request.method,
            "user": getattr(request.state, "user_id", None),
            "context": filtered_context,
            "error_code": exc.code.value if isinstance(exc.code, BizCode) else exc.code,
            "cause": str(exc.cause) if exc.cause else None
        }
    )
    biz_code = exc.code if isinstance(exc.code, BizCode) else BizCode.FORBIDDEN
    status_code = HTTP_MAPPING.get(biz_code, 403)
    return JSONResponse(
        status_code=status_code,
        content=fail(code=biz_code.value, msg=filtered_message, error=filtered_message)
    )


# 处理认证异常
@app.exception_handler(AuthenticationException)
async def authentication_exception_handler(request: Request, exc: AuthenticationException):
    """处理认证异常"""
    if is_versioned_upload(request):
        return _upload_rejection(request, exc, 401, headers={"WWW-Authenticate": "Bearer"})
    # 过滤敏感信息
    filtered_message, filtered_context = SensitiveDataFilter.filter_message(exc.message, exc.context)

    logger.warning(
        f"Authentication error: {filtered_message}",
        extra={
            "path": request.url.path,
            "method": request.method,
            "context": filtered_context,
            "error_code": exc.code.value if isinstance(exc.code, BizCode) else exc.code,
            "cause": str(exc.cause) if exc.cause else None
        }
    )
    biz_code = exc.code if isinstance(exc.code, BizCode) else BizCode.UNAUTHORIZED
    status_code = HTTP_MAPPING.get(biz_code, 401)
    return JSONResponse(
        status_code=status_code,
        content=fail(code=biz_code.value, msg=filtered_message, error=filtered_message)
    )


# 处理授权异常
@app.exception_handler(AuthorizationException)
async def authorization_exception_handler(request: Request, exc: AuthorizationException):
    """处理授权异常"""
    if is_versioned_upload(request):
        return _upload_rejection(request, exc, 403)
    # 过滤敏感信息
    filtered_message, filtered_context = SensitiveDataFilter.filter_message(exc.message, exc.context)

    logger.warning(
        f"Authorization error: {filtered_message}",
        extra={
            "path": request.url.path,
            "method": request.method,
            "context": filtered_context,
            "error_code": exc.code.value if isinstance(exc.code, BizCode) else exc.code,
            "cause": str(exc.cause) if exc.cause else None
        }
    )
    biz_code = exc.code if isinstance(exc.code, BizCode) else BizCode.FORBIDDEN
    status_code = HTTP_MAPPING.get(biz_code, 403)
    return JSONResponse(
        status_code=status_code,
        content=fail(code=biz_code.value, msg=filtered_message, error=filtered_message)
    )


# 处理文件上传异常
@app.exception_handler(FileUploadException)
async def file_upload_exception_handler(request: Request, exc: FileUploadException):
    """处理文件上传异常"""
    if is_versioned_upload(request):
        return _upload_rejection(request, exc, 400)
    # 过滤敏感信息
    filtered_message, filtered_context = SensitiveDataFilter.filter_message(exc.message, exc.context)

    logger.error(
        f"File upload error: {filtered_message}",
        extra={
            "path": request.url.path,
            "method": request.method,
            "context": filtered_context,
            "error_code": exc.code.value if isinstance(exc.code, BizCode) else exc.code,
            "cause": str(exc.cause) if exc.cause else None
        },
        exc_info=exc.cause is not None
    )
    biz_code = exc.code if isinstance(exc.code, BizCode) else BizCode.FILE_READ_ERROR
    status_code = HTTP_MAPPING.get(biz_code, 500)
    return JSONResponse(
        status_code=status_code,
        content=fail(code=biz_code.value, msg=filtered_message, error=filtered_message)
    )


# 处理限流异常
@app.exception_handler(RateLimitException)
async def rate_limit_exception_handler(request: Request, exc: RateLimitException):
    """处理限流异常"""
    if is_versioned_upload(request):
        code = coerce_code(exc.code) or BizCode.RATE_LIMIT_EXCEEDED
        return _upload_rejection(
            request, exc, http_status_for(code), code=code,
            headers={name: str(value) for name, value in
                     (exc.context.get("rate_limit_headers") or {}).items()},
        )
    # 过滤敏感信息
    filtered_message, filtered_context = SensitiveDataFilter.filter_message(exc.message, exc.context)

    logger.warning(
        f"Rate limit exceeded: {filtered_message}",
        extra={
            "path": request.url.path,
            "method": request.method,
            "context": filtered_context,
            "error_code": exc.code.value if isinstance(exc.code, BizCode) else exc.code,
            "cause": str(exc.cause) if exc.cause else None
        }
    )

    biz_code = exc.code if isinstance(exc.code, BizCode) else BizCode.RATE_LIMITED
    status_code = HTTP_MAPPING.get(biz_code, 429)

    # 创建响应对象并添加限流头信息
    response = JSONResponse(
        status_code=status_code,
        content=fail(code=biz_code.value, msg=filtered_message, error=filtered_message)
    )

    # 添加限流相关的响应头
    rate_headers = exc.context.get("rate_limit_headers", {}) if exc.context else {}
    for header_name, header_value in rate_headers.items():
        response.headers[header_name] = str(header_value)

    return response


# 业务异常统一处理（使用业务错误码）
@app.exception_handler(BusinessException)
async def business_exception_handler(request: Request, exc: BusinessException):
    """处理通用业务异常"""
    if is_versioned_upload(request):
        numeric = coerce_code(exc.code) or BizCode.BAD_REQUEST
        status = 401 if numeric == BizCode.API_KEY_NOT_FOUND else http_status_for(numeric)
        if numeric in {BizCode.API_KEY_NOT_FOUND, BizCode.DB_ERROR} and isinstance(
            exc.cause or exc.__cause__ or exc.__context__,
            (OperationalError, ConnectionError, TimeoutError),
        ):
            return _upload_rejection(request, exc, 503)
        headers = {
            name: str(value)
            for name, value in (
                (exc.context.get("headers") or {}) | (exc.context.get("rate_limit_headers") or {})
            ).items()
        }
        if status == 401 and "x-api-key" not in request.headers:
            headers.setdefault("WWW-Authenticate", "Bearer")
        return _upload_rejection(request, exc, status, code=numeric, headers=headers)
    filtered_message, filtered_context = SensitiveDataFilter.filter_message(exc.message, exc.context)
    numeric = coerce_code(exc.code)
    if numeric is None:
        numeric = BizCode.BAD_REQUEST.value
    language = getattr(request.state, "language", None) or get_current_locale()

    logger.error(
        f"Business error: {filtered_message}",
        extra={
            "path": request.url.path,
            "method": request.method,
            "context": filtered_context,
            "error_code": exc.code.value if isinstance(exc.code, BizCode) else exc.code,
            "code": numeric,
            "code_name": code_name(numeric),
            "msg_locale": language,
            "trace_id": getattr(request.state, "trace_id", None),
            "source_service": "api",
            "cause": str(exc.cause) if exc.cause else None,
        },
        exc_info=exc.cause is not None,
    )
    status_code = http_status_for(numeric)
    display = user_message(numeric, language) or filtered_message
    detail = format_diagnostics(
        trace_id=getattr(request.state, "trace_id", None),
        detail=filtered_message,
    )
    response = JSONResponse(
        status_code=status_code,
        content=fail(numeric, display, error=detail),
    )

    # Context headers such as WWW-Authenticate are part of the auth contract.
    context_headers = exc.context.get("headers", {}) if exc.context else {}
    for header_name, header_value in context_headers.items():
        response.headers[header_name] = str(header_value)

    # 添加限流相关的响应头
    rate_headers = exc.context.get("rate_limit_headers", {}) if exc.context else {}
    for header_name, header_value in rate_headers.items():
        response.headers[header_name] = str(header_value)

    return response


# 运行期渠道链异常（spec §11.2）：门面外漏的空链/耗尽 → 409 业务错误统一出口
@app.exception_handler(NoAvailableChannelError)
@app.exception_handler(ChannelSwitchExhaustedError)
async def channel_failover_exception_handler(request: Request, exc: Exception):
    return await business_exception_handler(request, channel_error_to_business(exc))


# 模型服务已归类的调用失败（含 402 额度不足分级）：透传服务侧业务码与分级文案，
# 诊断串只进 error 字段。未捕获时会退化成 10001 + 诊断串当 msg 的错误形态。
@app.exception_handler(ModelInvokeFailedError)
async def model_invoke_failed_handler(request: Request, exc: ModelInvokeFailedError):
    code = coerce_code(exc.biz_code)
    if code in (None, BizCode.OK.value):
        code = BizCode.INTERNAL_ERROR.value
    language = getattr(request.state, "language", None) or get_current_locale()
    trace_id = getattr(request.state, "trace_id", None)
    display = exc.user_msg or user_message(code, language)
    detail = format_diagnostics(trace_id=trace_id, detail=exc.detail or str(exc))
    logger.error(
        "Model invoke failed code=%s code_name=%s msg_locale=%s upstream_status=%s "
        "channel_id=%s attempts=%s retryable=%s trace_id=%s detail=%s",
        code,
        code_name(code),
        language,
        exc.http_status,
        exc.channel_id,
        exc.attempts,
        exc.retryable,
        trace_id,
        exc.detail,
    )
    return JSONResponse(
        status_code=http_status_for(code),
        content=fail(code=code, msg=display, error=detail),
    )


@app.exception_handler(KnowledgeClientError)
async def knowledge_client_exception_handler(
    request: Request,
    exc: KnowledgeClientError,
):
    """Preserve upstream business errors and normalize transport failures."""
    if is_versioned_upload(request):
        return _upload_rejection(request, exc, 503)

    if isinstance(exc, KnowledgeServiceError):
        status_code = exc.status_code if 400 <= exc.status_code <= 599 else 503
        code = exc.code
        diagnostic = SensitiveDataFilter.filter_string(exc.diagnostic)
        trace_id = exc.trace_id
        headers = exc.headers
        legacy_message = exc.user_message
    else:
        from app.integrations.knowledge.errors import (
            KnowledgeProtocolError,
            KnowledgeTimeoutError,
        )

        status_code = 503
        code = (
            BizCode.KB_UPSTREAM_RESPONSE_INVALID if isinstance(exc, KnowledgeProtocolError)
            else BizCode.KB_REQUEST_TIMEOUT if isinstance(exc, KnowledgeTimeoutError)
            else BizCode.KB_HTTP_SERVICE_UNAVAILABLE
        )
        diagnostic = format_diagnostics(detail=type(exc).__name__)
        trace_id = getattr(request.state, "trace_id", None)
        headers = {}
        legacy_message = None
    locale = getattr(request.state, "language", settings.I18N_DEFAULT_LANGUAGE)
    message = (
        legacy_message
        if isinstance(exc, KnowledgeServiceError) and 200 <= exc.status_code < 300
        else knowledge_message(code, locale, legacy_message=legacy_message)
    )
    logger.error(
        "Knowledge client error type=%s status=%s code=%s trace_id=%s diagnostic=%s",
        type(exc).__name__,
        status_code,
        code,
        trace_id,
        diagnostic,
        exc_info=exc,
    )
    response = JSONResponse(
        status_code=status_code,
        content=fail(code=code, msg=message, error=diagnostic),
        headers={
            key: value
            for key, value in headers.items()
            if key.lower() not in {"content-length", "content-type"}
        },
    )
    if is_known_code(code):
        response.headers["Content-Language"] = locale
    if trace_id:
        response.headers["X-Trace-Id"] = trace_id
    return response


# 统一异常处理：将HTTPException转换为统一响应结构（支持国际化）
@app.exception_handler(StarletteHTTPException)
async def http_exception_handler(request: Request, exc: StarletteHTTPException):
    """处理HTTP异常，支持国际化"""
    if is_versioned_upload(request):
        return _upload_rejection(request, exc, exc.status_code, headers=exc.headers)
    # 获取当前语言
    language = getattr(request.state, "language", settings.I18N_DEFAULT_LANGUAGE)
    
    # 获取翻译服务
    translation_service = get_translation_service()
    
    # 尝试翻译标准HTTP错误
    error_key_map = {
        400: "errors.common.bad_request",
        401: "errors.common.unauthorized",
        403: "errors.common.forbidden",
        404: "errors.common.not_found",
        405: "errors.common.method_not_allowed",
        409: "errors.common.conflict",
        413: "errors.common.payload_too_large",
        422: "errors.common.validation_failed",
        429: "errors.common.too_many_requests",
        500: "errors.common.internal_error",
        502: "errors.common.bad_gateway",
        503: "errors.common.service_unavailable",
        504: "errors.common.gateway_timeout",
    }
    
    # 如果有对应的翻译键，使用翻译
    if exc.status_code in error_key_map:
        translated_message = translation_service.translate(
            error_key_map[exc.status_code],
            language
        )
    else:
        # 否则过滤原始消息
        translated_message = SensitiveDataFilter.filter_string(str(exc.detail))
    
    logger.warning(
        f"HTTP exception: {translated_message}",
        extra={
            "path": request.url.path,
            "method": request.method,
            "status_code": exc.status_code,
            "language": language
        }
    )
    
    # Framework-raised HTTPExceptions carry no BizCode; translate the status
    # once at this boundary so the envelope always exposes a business code.
    biz_code = HTTP_STATUS_TO_BIZ_CODE.get(exc.status_code)
    if biz_code is None:
        biz_code = (
            BizCode.INTERNAL_ERROR if exc.status_code >= 500 else BizCode.BAD_REQUEST
        )

    return JSONResponse(
        status_code=exc.status_code,
        content=fail(code=biz_code.value, msg=translated_message, error=exc.detail),
        headers=exc.headers,
    )


# 捕获未处理的异常，返回统一错误结构（支持国际化）
@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception):
    """处理未捕获的异常，支持国际化"""
    if is_versioned_upload(request):
        if isinstance(exc, KnowledgeContextError):
            return _upload_rejection(request, exc, 403)
        return _upload_rejection(request, exc, 503 if isinstance(exc, OperationalError) else 500)
    # 获取当前语言
    language = getattr(request.state, "language", settings.I18N_DEFAULT_LANGUAGE)
    
    # 获取翻译服务
    translation_service = get_translation_service()
    
    # 记录完整的堆栈跟踪（日志过滤器会自动过滤敏感信息）
    logger.error(
        f"Unhandled exception: {exc}",
        extra={
            "path": request.url.path,
            "method": request.method,
            "exception_type": type(exc).__name__,
            "language": language,
            "traceback": traceback.format_exc()
        },
        exc_info=True
    )

    # 生产环境隐藏详细错误信息
    environment = os.getenv("ENVIRONMENT", "development")
    if environment == "production":
        # 使用翻译的通用错误消息
        message = translation_service.translate(
            "errors.common.internal_error",
            language
        )
    else:
        # 开发环境也要过滤敏感信息
        message = SensitiveDataFilter.filter_string(str(exc))

    return JSONResponse(
        status_code=500,
        content=fail(code=BizCode.INTERNAL_ERROR.value, msg=message, error=message)
    )


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
