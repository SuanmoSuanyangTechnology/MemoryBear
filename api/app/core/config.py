import os
from pathlib import Path
from typing import Annotated, Literal, Optional

from dotenv import load_dotenv
from pydantic import Field, TypeAdapter

load_dotenv()

# Values that shipped in the repository (docs, templates, old code defaults).
# They are public, so accepting them would make JWT forgery trivial for anyone
# who knows an active user id. Keep this list in sync across services.
_PLACEHOLDER_SECRET_KEYS = frozenset(
    {
        "a_default_secret_key_that_is_long_and_random",
        "your-secret-key-here",
        "your-secret-key-here-generate-with-openssl-rand-hex-32",
    }
)


def _require_secret_key(raw: str | None) -> str:
    """Return a deployment-unique SECRET_KEY or fail startup.

    SECRET_KEY signs access/refresh JWTs, share tokens and signed file URLs.
    Falling back to a public literal turns all of them into forgeable values,
    so a missing, placeholder or low-entropy key is a configuration error.
    """
    value = (raw or "").strip()
    if not value:
        raise RuntimeError(
            "SECRET_KEY is not set; generate one with `openssl rand -hex 32` "
            "and configure it for this deployment"
        )
    if value in _PLACEHOLDER_SECRET_KEYS:
        raise RuntimeError(
            "SECRET_KEY is a published placeholder; generate a unique value with "
            "`openssl rand -hex 32` and rotate any deployment that used it"
        )
    if len(value.encode("utf-8")) < 32:
        raise RuntimeError(
            "SECRET_KEY must be at least 32 bytes; generate one with "
            "`openssl rand -hex 32`"
        )
    return value


def _resolve_usage_stream() -> str:
    """Resolve the deployment-scoped usage stream name.

    An explicit MODEL_USAGE_STREAM wins; otherwise the key is derived from
    DB_NAME so deployments sharing one Redis but owning separate databases
    consume only their own usage events.
    """
    explicit = os.getenv("MODEL_USAGE_STREAM", "").strip()
    if explicit:
        if any(ch.isspace() for ch in explicit):
            raise RuntimeError("MODEL_USAGE_STREAM must not contain whitespace")
        return explicit
    db_name = os.getenv("DB_NAME", "redbear-mem").strip()
    if not db_name or any(ch.isspace() for ch in db_name):
        raise RuntimeError("DB_NAME must be non-empty without whitespace to derive MODEL_USAGE_STREAM")
    return f"model:usage:{db_name}"


class Settings:
    # ========================================================================
    # Deployment Mode Configuration
    # ========================================================================
    # community: 社区版（开源，功能受限）
    # cloud: SaaS 云服务版（全功能，按量计费）
    # enterprise: 企业私有化版（License 控制）
    DEPLOYMENT_MODE: str = os.getenv("DEPLOYMENT_MODE", "community")

    # License 配置（企业版）
    LICENSE_FILE: str = os.getenv("LICENSE_FILE", "/etc/app/license.json")
    LICENSE_SERVER_URL: str = os.getenv("LICENSE_SERVER_URL", "https://license.yourcompany.com")

    # 计费服务配置（SaaS 版）
    BILLING_SERVICE_URL: str = os.getenv("BILLING_SERVICE_URL", "")

    # 基础 URL（用于 SSO 回调等）
    BASE_URL: str = os.getenv("BASE_URL", "http://localhost:8000")
    FRONTEND_URL: str = os.getenv("FRONTEND_URL", "http://localhost:3000")

    ENABLE_SINGLE_WORKSPACE: bool = os.getenv("ENABLE_SINGLE_WORKSPACE", "true").lower() == "true"
    # API Keys Configuration
    OPENAI_API_KEY: str = os.getenv("OPENAI_API_KEY", "")
    DASHSCOPE_API_KEY: str = os.getenv("DASHSCOPE_API_KEY", "")

    # Speed Bear Service Configuration
    SPEEDBEAR_BASE_URL: str = os.getenv("SPEEDBEAR_BASE_URL", "https://testspeedbear.redbearai.com")
    SPEEDBEAR_AUTH_KEY: str = os.getenv("SPEEDBEAR_AUTH_KEY", "")
    SPEEDBEAR_TIMEOUT: float = float(os.getenv("SPEEDBEAR_TIMEOUT", "30"))
    SPEEDBEAR_SYSTEM_TENANT_ID: str = os.getenv(
        "SPEEDBEAR_SYSTEM_TENANT_ID", "00000000-0000-0000-0000-000000000000"
    )

    # LiteSkill (MemorySkills) 内部管理接口配置（运营查看后台调用）
    LITESKILL_BASE_URL: str = os.getenv("LITESKILL_BASE_URL", "http://liteskill:8010")
    # 服务间凭证；必须与 LiteSkill 侧 INTERNAL_ADMIN_TOKEN 一致
    LITESKILL_INTERNAL_TOKEN: str = os.getenv("LITESKILL_INTERNAL_TOKEN", "")
    LITESKILL_TIMEOUT: float = float(os.getenv("LITESKILL_TIMEOUT", "10"))

    # 社区市场运营后台（/sys/market 转发到 market-service / application-service）
    MARKET_SERVICE_BASE_URL: str = os.getenv(
        "MARKET_SERVICE_BASE_URL", "http://market-service:8080"
    )
    # 服务间凭证；market-service 与 application-service 两侧同值
    MARKET_SERVICE_INTERNAL_TOKEN: str = os.getenv("MARKET_SERVICE_INTERNAL_TOKEN", "")
    MARKET_SERVICE_TIMEOUT: float = float(os.getenv("MARKET_SERVICE_TIMEOUT", "10"))
    MARKET_SERVICE_WRITE_TIMEOUT: float = float(
        os.getenv("MARKET_SERVICE_WRITE_TIMEOUT", "60")
    )
    # 运营导入解析与整包审核编排；含文件上传与 MCP 可用性测试，需长超时
    APPLICATION_SERVICE_BASE_URL: str = os.getenv(
        "APPLICATION_SERVICE_BASE_URL", "http://application-service:8080"
    )
    APPLICATION_SERVICE_OPERATOR_TIMEOUT: float = float(
        os.getenv("APPLICATION_SERVICE_OPERATOR_TIMEOUT", "120")
    )

    # identity-service 内部管理面（P2-W3 租户管理员读写；仅内网可达）
    IDENTITY_SERVICE_BASE_URL: str = os.getenv(
        "IDENTITY_SERVICE_BASE_URL", "http://identity-service:8001"
    )
    IDENTITY_SERVICE_CONNECT_TIMEOUT: float = float(
        os.getenv("IDENTITY_SERVICE_CONNECT_TIMEOUT", "5")
    )
    IDENTITY_SERVICE_READ_TIMEOUT: float = float(
        os.getenv("IDENTITY_SERVICE_READ_TIMEOUT", "10")
    )
    # SSO 新租户绑定 SpeedBear 失败时的策略（轮询重试后仍失败时生效）：
    #   true  = 严格模式：物理回滚本次新建的租户及其临时数据，本次登录失败
    #   false = 宽松模式：保留租户，返回「未绑定成功，请联系管理员」提示
    SSO_REQUIRE_SPEEDBEAR_BINDING: bool = (
        os.getenv("SSO_REQUIRE_SPEEDBEAR_BINDING", "true").lower() == "true"
    )

    # Neo4j Configuration (记忆系统数据库)
    NEO4J_URI: str = os.getenv("NEO4J_URI", "bolt://1.94.111.67:7687")
    NEO4J_USERNAME: str = os.getenv("NEO4J_USERNAME", "neo4j")
    NEO4J_PASSWORD: str = os.getenv("NEO4J_PASSWORD", "")
    # Neo4j 连接池参数（通过环境变量可配）
    # 默认值参考文档建议值，兼顾资源占用与并发需求
    NEO4J_MAX_POOL_SIZE: int = int(os.getenv("NEO4J_MAX_POOL_SIZE", "30"))
    NEO4J_ACQ_TIMEOUT: float = float(os.getenv("NEO4J_ACQ_TIMEOUT", "30.0"))
    NEO4J_MAX_CONN_LIFETIME: int = int(os.getenv("NEO4J_MAX_CONN_LIFETIME", "3600"))
    NEO4J_CONN_TIMEOUT: float = float(os.getenv("NEO4J_CONN_TIMEOUT", "30.0"))

    # Database configuration (Postgres)
    DB_HOST: str = os.getenv("DB_HOST", "127.0.0.1")
    DB_PORT: int = int(os.getenv("DB_PORT", "5432"))
    DB_USER: str = os.getenv("DB_USER", "postgres")
    DB_PASSWORD: str = os.getenv("DB_PASSWORD", "password")
    DB_NAME: str = os.getenv("DB_NAME", "redbear-mem")
    # Deployment-scoped usage stream shared by the local metering publisher and
    # the alert consumer; derived from DB_NAME unless explicitly overridden.
    MODEL_USAGE_STREAM: str = _resolve_usage_stream()
    DB_POOL_SIZE: int = int(os.getenv("DB_POOL_SIZE", "50"))
    DB_MAX_OVERFLOW: int = int(os.getenv("DB_MAX_OVERFLOW", "20"))
    DB_POOL_RECYCLE: int = int(os.getenv("DB_POOL_RECYCLE", "1800"))
    DB_POOL_TIMEOUT: int = int(os.getenv("DB_POOL_TIMEOUT", "30"))
    DB_POOL_PRE_PING: bool = os.getenv("DB_POOL_PRE_PING", "true").lower() == "true"

    # 多 Agent 流式请求并发闸门（单进程）：超出上限的请求排队等待，避免同时占满 DB 连接池。
    # 一个请求在准备阶段会同时持有共享 session 连接并另开独立连接，峰值远大于 1，
    # 上限建议 <= (DB_POOL_SIZE + DB_MAX_OVERFLOW) / 4。0 表示不限制。
    MULTI_AGENT_STREAM_MAX_CONCURRENCY: int = int(os.getenv("MULTI_AGENT_STREAM_MAX_CONCURRENCY", "16"))
    # 排队等待上限（秒），超时下发 error 事件；0 表示一直等
    MULTI_AGENT_STREAM_QUEUE_TIMEOUT: float = float(os.getenv("MULTI_AGENT_STREAM_QUEUE_TIMEOUT", "120"))

    # Batch persist queue for async message persistence
    BATCH_PERSIST_QUEUE_SIZE: int = int(os.getenv("BATCH_PERSIST_QUEUE_SIZE", "10000"))
    BATCH_PERSIST_MAX_BATCH: int = int(os.getenv("BATCH_PERSIST_MAX_BATCH", "50"))
    BATCH_PERSIST_MAX_WAIT_MS: int = int(os.getenv("BATCH_PERSIST_MAX_WAIT_MS", "500"))
    BATCH_PERSIST_PUT_TIMEOUT_MS: int = int(os.getenv("BATCH_PERSIST_PUT_TIMEOUT_MS", "100"))

    # Memory retrieval display queue (PG snapshot of user-visible memory reads)
    MEMORY_RETRIEVAL_DISPLAY_QUEUE_SIZE: int = int(
        os.getenv("MEMORY_RETRIEVAL_DISPLAY_QUEUE_SIZE", "5000")
    )
    MEMORY_RETRIEVAL_DISPLAY_MAX_BATCH: int = int(
        os.getenv("MEMORY_RETRIEVAL_DISPLAY_MAX_BATCH", "50")
    )
    MEMORY_RETRIEVAL_DISPLAY_MAX_WAIT_MS: int = int(
        os.getenv("MEMORY_RETRIEVAL_DISPLAY_MAX_WAIT_MS", "500")
    )

    DB_AUTO_UPGRADE = os.getenv("DB_AUTO_UPGRADE", "false").lower() == "true"

    # 测试路由开关（/api/test/*，内部调试用）：默认关闭（全路由 404）；本地调试在 .env 显式置 true
    ENABLE_TEST_ROUTES: bool = os.getenv("ENABLE_TEST_ROUTES", "false").lower() == "true"

    # Health probe configuration
    READINESS_CHECK_TIMEOUT_SECONDS: float = float(
        os.getenv("READINESS_CHECK_TIMEOUT_SECONDS", "2.0")
    )

    # Redis configuration
    REDIS_HOST: str = os.getenv("REDIS_HOST", "127.0.0.1")
    REDIS_PORT: int = int(os.getenv("REDIS_PORT", "6379"))
    REDIS_DB: int = int(os.getenv("REDIS_DB", "1"))
    REDIS_PASSWORD: str = os.getenv("REDIS_PASSWORD", "")
    REDIS_POOL_SIZE: int = int(os.getenv("REDIS_POOL_SIZE", "100"))

    # LangGraph checkpoint 外置存储（P0-2）
    # 协作模式（handoffs）与 workflow 引擎的图状态后端。默认 redis：
    # 多 worker / 重启后同一会话的 handoff 历史与中断恢复点不丢，TTL 自动回收。
    # 设为 memory 可退回进程内 InMemorySaver（单进程调试用）。
    LANGGRAPH_CHECKPOINT_BACKEND: str = os.getenv("LANGGRAPH_CHECKPOINT_BACKEND", "redis")
    # checkpoint 复用 Redis 实例，默认与 REDIS_DB 同库；与业务缓存的隔离靠 key 前缀
    # （cluster: / workflow:）。需要物理隔离时显式设置本变量指向独立 DB。
    LANGGRAPH_CHECKPOINT_REDIS_DB: int = int(os.getenv("LANGGRAPH_CHECKPOINT_REDIS_DB", os.getenv("REDIS_DB", "1")))
    LANGGRAPH_CHECKPOINT_POOL_SIZE: int = int(os.getenv("LANGGRAPH_CHECKPOINT_POOL_SIZE", "20"))
    # 滑动 TTL（秒），默认 7 天：每次写入刷新，会话静默后自动回收，取代 Cron prune。
    LANGGRAPH_CHECKPOINT_TTL: int = int(os.getenv("LANGGRAPH_CHECKPOINT_TTL", str(7 * 24 * 3600)))

    # ElasticSearch configuration
    ELASTICSEARCH_HOST: str = os.getenv("ELASTICSEARCH_HOST", "https://127.0.0.1")
    ELASTICSEARCH_PORT: int = int(os.getenv("ELASTICSEARCH_PORT", "9200"))
    ELASTICSEARCH_USERNAME: str = os.getenv("ELASTICSEARCH_USERNAME", "elastic")
    ELASTICSEARCH_PASSWORD: str = os.getenv("ELASTICSEARCH_PASSWORD", "")
    ELASTICSEARCH_VERIFY_CERTS: bool = os.getenv("ELASTICSEARCH_VERIFY_CERTS", "False").lower() == "true"
    ELASTICSEARCH_CA_CERTS: str = os.getenv("ELASTICSEARCH_CA_CERTS", "")
    ELASTICSEARCH_REQUEST_TIMEOUT: int = int(os.getenv("ELASTICSEARCH_REQUEST_TIMEOUT", "100000"))
    ELASTICSEARCH_RETRY_ON_TIMEOUT: bool = os.getenv("ELASTICSEARCH_RETRY_ON_TIMEOUT", "True").lower() == "true"
    ELASTICSEARCH_MAX_RETRIES: int = int(os.getenv("ELASTICSEARCH_MAX_RETRIES", "10"))
    # 允许本进程索引定义低于线上版本时继续启动（默认关闭，仅供回滚等旧代码连新索引的场景）。
    # 开启后，线上 `_meta.redbear_memory_storage` 的 schema_version/generation 高于本进程配置时
    # 不再报 "refusing automatic downgrade"，而是直接复用线上索引（不重建、不改 mapping）。
    # 风险：本进程 mapping 可能落后于线上，新字段会按 dynamic_template 落为 keyword，
    # 类型已变更的字段检索/写入可能失败；正式环境应保持关闭。
    ES_ALLOW_DOWNGRADE: bool = os.getenv("ES_ALLOW_DOWNGRADE", "false").lower() == "true"

    # Qdrant configuration (optional vector/full-text projection backend).
    # The Qdrant client is only created when QDRANT_URL is set or MEMORY_READ_BACKEND=QDRANT.
    # Blank values (as in env.example) fall back to the defaults.
    QDRANT_URL: str = (os.getenv("QDRANT_URL") or "").strip()
    QDRANT_API_KEY: str = (os.getenv("QDRANT_API_KEY") or "").strip()
    QDRANT_TIMEOUT: int = int((os.getenv("QDRANT_TIMEOUT") or "").strip() or "30")
    QDRANT_GRPC_PORT: int = int((os.getenv("QDRANT_GRPC_PORT") or "").strip() or "6334")
    QDRANT_PREFER_GRPC: bool = (os.getenv("QDRANT_PREFER_GRPC") or "").strip().lower() == "true"
    QDRANT_COLLECTION_PREFIX: str = (os.getenv("QDRANT_COLLECTION_PREFIX") or "").strip() or "memory_"
    # Comma-separated embedding dimensions that get a named dense vector in each collection.
    # List only the dimensions your embedding models use: every named vector costs storage.
    QDRANT_EMBEDDING_DIMENSIONS: str = (os.getenv("QDRANT_EMBEDDING_DIMENSIONS") or "").strip() or "1024"

    # Memory storage read backend（记忆存储读取后端，BackendFactory.get_read_client 使用）
    # 可选值: ELASTIC / NEO4J / QDRANT；加载时统一去除空白并转为大写，非法值在工厂初始化时快速失败
    MEMORY_READ_BACKEND: str = os.getenv("MEMORY_READ_BACKEND", "ELASTIC").strip().upper()

    KNOWLEDGE_RETRIEVAL_MAX_WORKERS: int = int(os.getenv("KNOWLEDGE_RETRIEVAL_MAX_WORKERS", "3"))
    KNOWLEDGE_RETRIEVAL_GRAPH_MAX_CONCURRENCY: int = int(
        os.getenv("KNOWLEDGE_RETRIEVAL_GRAPH_MAX_CONCURRENCY", "2")
    )
    KNOWLEDGE_GRAPH_EXTRACT_MAX_CONCURRENCY: int = max(
        1,
        min(16, int(os.getenv("KNOWLEDGE_GRAPH_EXTRACT_MAX_CONCURRENCY", "4"))),
    )
    KNOWLEDGE_GRAPH_RETRIEVAL_TIMEOUT_MS: int = max(
        100,
        min(30000, int(os.getenv("KNOWLEDGE_GRAPH_RETRIEVAL_TIMEOUT_MS", "15000"))),
    )

    KB_KNOWLEDGE_FOLDER_MAX_DEPTH: int = TypeAdapter(
        Annotated[int, Field(ge=1)]
    ).validate_python(os.getenv("KB_KNOWLEDGE_FOLDER_MAX_DEPTH", "3"))
    KB_FILE_FOLDER_MAX_DEPTH: int = TypeAdapter(
        Annotated[int, Field(ge=1)]
    ).validate_python(os.getenv("KB_FILE_FOLDER_MAX_DEPTH", "4"))

    # Independent knowledge service routing
    ENABLE_MEM_KNOWLEDGE: bool = os.getenv("ENABLE_MEM_KNOWLEDGE", "false").lower() == "true"
    MEM_KNOWLEDGE_BASE_URL: str = os.getenv("MEM_KNOWLEDGE_BASE_URL", "")
    MEM_KNOWLEDGE_CONNECT_TIMEOUT_SECONDS: float = float(
        os.getenv("MEM_KNOWLEDGE_CONNECT_TIMEOUT_SECONDS", "5")
    )
    MEM_KNOWLEDGE_POOL_TIMEOUT_SECONDS: float = float(
        os.getenv("MEM_KNOWLEDGE_POOL_TIMEOUT_SECONDS", "5")
    )
    MEM_KNOWLEDGE_READ_TIMEOUT_SECONDS: float = float(
        os.getenv("MEM_KNOWLEDGE_READ_TIMEOUT_SECONDS", "120")
    )
    MEM_KNOWLEDGE_WRITE_TIMEOUT_SECONDS: float = float(
        os.getenv("MEM_KNOWLEDGE_WRITE_TIMEOUT_SECONDS", "600")
    )
    MEM_KNOWLEDGE_STREAM_READ_TIMEOUT_SECONDS: float = float(
        os.getenv("MEM_KNOWLEDGE_STREAM_READ_TIMEOUT_SECONDS", "600")
    )
    MEM_KNOWLEDGE_MAX_CONNECTIONS: int = int(
        os.getenv("MEM_KNOWLEDGE_MAX_CONNECTIONS", "100")
    )
    MEM_KNOWLEDGE_MAX_KEEPALIVE_CONNECTIONS: int = int(
        os.getenv("MEM_KNOWLEDGE_MAX_KEEPALIVE_CONNECTIONS", "20")
    )
    MEM_KNOWLEDGE_HEALTH_TIMEOUT_SECONDS: float = float(
        os.getenv("MEM_KNOWLEDGE_HEALTH_TIMEOUT_SECONDS", "3")
    )

    # Migrated profile endpoints always use the independent profile service.
    MEMORY_PROFILE_BASE_URL: str = os.getenv("MEMORY_PROFILE_BASE_URL", "")
    MEMORY_PROFILE_CONNECT_TIMEOUT_SECONDS: float = float(
        os.getenv("MEMORY_PROFILE_CONNECT_TIMEOUT_SECONDS", "5")
    )
    MEMORY_PROFILE_POOL_TIMEOUT_SECONDS: float = float(
        os.getenv("MEMORY_PROFILE_POOL_TIMEOUT_SECONDS", "5")
    )
    MEMORY_PROFILE_READ_TIMEOUT_SECONDS: float = float(
        os.getenv("MEMORY_PROFILE_READ_TIMEOUT_SECONDS", "120")
    )
    MEMORY_PROFILE_WRITE_TIMEOUT_SECONDS: float = float(
        os.getenv("MEMORY_PROFILE_WRITE_TIMEOUT_SECONDS", "600")
    )
    MEMORY_PROFILE_HEALTH_TIMEOUT_SECONDS: float = float(
        os.getenv("MEMORY_PROFILE_HEALTH_TIMEOUT_SECONDS", "3")
    )
    MEMORY_PROFILE_MAX_CONNECTIONS: int = int(
        os.getenv("MEMORY_PROFILE_MAX_CONNECTIONS", "100")
    )
    MEMORY_PROFILE_MAX_KEEPALIVE_CONNECTIONS: int = int(
        os.getenv("MEMORY_PROFILE_MAX_KEEPALIVE_CONNECTIONS", "100")
    )

    # Independent model service routing（/api/models* 前缀代理；无开关：服务不可用即 fail-fast）
    MODEL_SERVICE_BASE_URL: str = os.getenv("MODEL_SERVICE_BASE_URL", "http://127.0.0.1:8080")
    MODEL_SERVICE_CONNECT_TIMEOUT_SECONDS: float = float(
        os.getenv("MODEL_SERVICE_CONNECT_TIMEOUT_SECONDS", "5")
    )
    MODEL_SERVICE_POOL_TIMEOUT_SECONDS: float = float(
        os.getenv("MODEL_SERVICE_POOL_TIMEOUT_SECONDS", "5")
    )
    MODEL_SERVICE_READ_TIMEOUT_SECONDS: float = float(
        os.getenv("MODEL_SERVICE_READ_TIMEOUT_SECONDS", "120")
    )
    MODEL_SERVICE_WRITE_TIMEOUT_SECONDS: float = float(
        os.getenv("MODEL_SERVICE_WRITE_TIMEOUT_SECONDS", "60")
    )
    MODEL_SERVICE_MAX_CONNECTIONS: int = int(
        os.getenv("MODEL_SERVICE_MAX_CONNECTIONS", "100")
    )
    MODEL_SERVICE_MAX_KEEPALIVE_CONNECTIONS: int = int(
        os.getenv("MODEL_SERVICE_MAX_KEEPALIVE_CONNECTIONS", "20")
    )
    # invoke 通道独立超时（服务连接池独立，口径不可与管理面整响应语义混用）：
    # IDLE 映射 httpx read，语义为**帧间隔**（管理面 READ=120 按整响应计，长文生成必破）；
    # 总时长不设上限——长文流式由业务侧取消决定，硬上限会截断正常生成。
    # IDLE=180：LLM 非流式（G2）整段无帧、首块即终块，服务侧 120s 首块档 + 网络抖动需留余量。
    MODEL_SERVICE_INVOKE_CONNECT_TIMEOUT_SECONDS: float = float(
        os.getenv("MODEL_SERVICE_INVOKE_CONNECT_TIMEOUT_SECONDS", "5")
    )
    MODEL_SERVICE_INVOKE_IDLE_TIMEOUT_SECONDS: float = float(
        os.getenv("MODEL_SERVICE_INVOKE_IDLE_TIMEOUT_SECONDS", "180")
    )
    MODEL_SERVICE_INVOKE_WRITE_TIMEOUT_SECONDS: float = float(
        os.getenv("MODEL_SERVICE_INVOKE_WRITE_TIMEOUT_SECONDS", "60")
    )
    # 媒体族（asr/image/video）invoke 档：媒体调用是「整段媒体操作」——上游任务式完成前
    # 宿主无帧可收（asr 服务侧轮询 1s/600s、image/video 任务轮询），IDLE 须大于服务侧
    # 媒体总档（≈660s = 600s 轮询上限 + 余量），否则宿主先断开而服务侧仍在轮询。
    MODEL_SERVICE_INVOKE_MEDIA_IDLE_TIMEOUT_SECONDS: float = float(
        os.getenv("MODEL_SERVICE_INVOKE_MEDIA_IDLE_TIMEOUT_SECONDS", "720")
    )

    # Xinference configuration
    XINFERENCE_URL: str = os.getenv("XINFERENCE_URL", "http://127.0.0.1")

    # LangSmith configuration
    LANGCHAIN_TRACING_V2: bool = os.getenv("LANGCHAIN_TRACING_V2", "false").lower() == "true"
    LANGCHAIN_TRACING: bool = os.getenv("LANGCHAIN_TRACING", "false").lower() == "true"
    LANGCHAIN_API_KEY: str = os.getenv("LANGCHAIN_API_KEY", "")
    LANGCHAIN_ENDPOINT: str = os.getenv("LANGCHAIN_ENDPOINT", "")

    # LLM Request Configuration
    LLM_TIMEOUT: float = float(os.getenv("LLM_TIMEOUT", "120.0"))
    # 探活连接建立的独立预算（秒）：快速暴露地址不可达，同时允许慢网关
    MODEL_VALIDATION_CONNECT_TIMEOUT: float = float(
        os.getenv("MODEL_VALIDATION_CONNECT_TIMEOUT", "10.0")
    )
    LLM_MAX_RETRIES: int = int(os.getenv("LLM_MAX_RETRIES", "2"))
    LLM_NETWORK_RETRY_ATTEMPTS: int = int(os.getenv("LLM_NETWORK_RETRY_ATTEMPTS", "3"))
    EMBEDDING_BATCH_SIZE: int = int(os.getenv("EMBEDDING_BATCH_SIZE", "10"))
    PREFERENCE_WRITE_TIMEOUT_SECONDS: float = float(
        os.getenv("PREFERENCE_WRITE_TIMEOUT_SECONDS", "300")
    )
    PREFERENCE_GATE_TIMEOUT_SECONDS: float = max(
        0.1, float(os.getenv("PREFERENCE_GATE_TIMEOUT_SECONDS", "3"))
    )
    PREFERENCE_RECALL_MAX_CONTEXT_MESSAGES: int = max(
        0, int(os.getenv("PREFERENCE_RECALL_MAX_CONTEXT_MESSAGES", "3"))
    )
    PREFERENCE_RECALL_MAX_CONTEXT_CHARS: int = (
        max(PREFERENCE_RECALL_MAX_CONTEXT_MESSAGES, 3) * 12000
    )
    PREFERENCE_RECALL_MAX_PREFERENCES: int = max(
        1, int(os.getenv("PREFERENCE_RECALL_MAX_PREFERENCES", "10"))
    )
    PREFERENCE_RECALL_TIMEOUT_MS: int = max(
        100, int(os.getenv("PREFERENCE_RECALL_TIMEOUT_MS", "3000"))
    )

    # BERT 共用服务地址（完整 /v1/rerank 路径）
    BERT_URL: str = os.getenv("BERT_URL", "")

    # 消息规整：新模型连接配置，不影响原 LLM。
    EXTRACT_PRUNING_ENABLED: bool = os.getenv("EXTRACT_PRUNING_ENABLED", "true").strip().lower() == "true"
    EXTRACT_PRUNING_URL: str = os.getenv("EXTRACT_PRUNING_URL", "").strip()
    EXTRACT_PRUNING_API_KEY: str = os.getenv("EXTRACT_PRUNING_API_KEY", "").strip()
    EXTRACT_PRUNING_MODEL: str = os.getenv("EXTRACT_PRUNING_MODEL", "extract-pruning").strip()
    # 单次新模型 HTTP 调用到完整响应的总预算，不含业务层等待或 LLM 回退。
    EXTRACT_PRUNING_REQUEST_TIMEOUT_SECONDS: float = max(
        0.1, float(os.getenv("EXTRACT_PRUNING_REQUEST_TIMEOUT_SECONDS", "60"))
    )

    # Fast Write emotion BERT
    FAST_WRITE_EMOTION_MODEL: str = os.getenv("FAST_WRITE_EMOTION_MODEL", "")
    FAST_WRITE_EMOTION_API_KEY: str = os.getenv("FAST_WRITE_EMOTION_API_KEY", "")
    # HTTPX 网络阶段超时；业务总耗时由调用方单独限制。
    FAST_WRITE_EMOTION_HTTP_TIMEOUT_SECONDS: float = max(
        0.1, float(os.getenv("FAST_WRITE_EMOTION_HTTP_TIMEOUT_SECONDS", "5.0"))
    )
    FAST_WRITE_EMOTION_TOTAL_TIMEOUT_SECONDS: float = max(
        0.1, float(os.getenv("FAST_WRITE_EMOTION_TOTAL_TIMEOUT_SECONDS", "3.0"))
    )
    # 情绪回复在首个 LLM token 前的可选策略链路预算；超时降级为原提示词。
    EMOTION_REPLY_INJECTION_TIMEOUT_SECONDS: float = max(
        0.01, float(os.getenv("EMOTION_REPLY_INJECTION_TIMEOUT_SECONDS", "2.0"))
    )

    # Scene continuity BERT (/v1/rerank)
    SCENE_CONTINUITY_URL: str = os.getenv("SCENE_CONTINUITY_URL", "")
    SCENE_CONTINUITY_API_KEY: str = os.getenv("SCENE_CONTINUITY_API_KEY", "")
    SCENE_CONTINUITY_MODEL: str = os.getenv("SCENE_CONTINUITY_MODEL", "topic-shift-detector")
    SCENE_CONTINUITY_TIMEOUT_SECONDS: float = max(
        0.1, float(os.getenv("SCENE_CONTINUITY_TIMEOUT_SECONDS", "2.0"))
    )
    # BERT + LLM 兜底共用的截止时间；BERT 无独立预算，其上限即 SCENE_CONTINUITY_TIMEOUT_SECONDS，
    # 该值若接近总时长，BERT 会吃掉共享预算使兜底无时间可跑。
    FAST_WRITE_SCENE_TOTAL_TIMEOUT_SECONDS: float = max(
        0.1, float(os.getenv("FAST_WRITE_SCENE_TOTAL_TIMEOUT_SECONDS", "5.0"))
    )
    FAST_WRITE_SCENE_LLM_TIMEOUT_SECONDS: float = max(
        0.1, float(os.getenv("FAST_WRITE_SCENE_LLM_TIMEOUT_SECONDS", "3.0"))
    )
    # LLM 兜底首次调用之外允许的重试次数；JSON 校验失败与调用抛异常都计入。
    # 与 LLM_TIMEOUT_SECONDS 是双重上限，谁先到谁生效（实际调用数 = 本值 + 1）。
    FAST_WRITE_SCENE_LLM_MAX_RETRIES: int = max(
        0, int(os.getenv("FAST_WRITE_SCENE_LLM_MAX_RETRIES", "10"))
    )
    # 反思别名归并分类模型；复用 BERT_URL。
    ALIAS_RECOGNITION_API_KEY: str = os.getenv("ALIAS_RECOGNITION_API_KEY", "")
    ALIAS_RECOGNITION_MODEL: str = os.getenv("ALIAS_RECOGNITION_MODEL", "alias-recognition")
    ALIAS_RECOGNITION_TIMEOUT_SECONDS: float = max(
        0.1, float(os.getenv("ALIAS_RECOGNITION_TIMEOUT_SECONDS", "10"))
    )
    ALIAS_RECOGNITION_CONCURRENCY: int = max(
        1, int(os.getenv("ALIAS_RECOGNITION_CONCURRENCY", "4"))
    )
    # 反思实体去重专用模型（GPUStack /model/proxy/predict）
    ENTITY_DEDUP_URL: str = os.getenv("ENTITY_DEDUP_URL", "")
    ENTITY_DEDUP_API_KEY: str = os.getenv("ENTITY_DEDUP_API_KEY", "")
    ENTITY_DEDUP_MODEL: str = os.getenv("ENTITY_DEDUP_MODEL", "entity-dedup")
    ENTITY_DEDUP_TIMEOUT_SECONDS: float = max(
        0.1, float(os.getenv("ENTITY_DEDUP_TIMEOUT_SECONDS", "10"))
    )
    # Statement 三分类小模型（statement 拆分阶段 2，/v1/rerank 打分，复用 BERT_URL；Key/Model 留空则全量走备用 LLM 兜底）
    STATEMENT_CLASSIFIER_TIMEOUT_SECONDS: float = max(
        0.1, float(os.getenv("STATEMENT_CLASSIFIER_TIMEOUT_SECONDS", "10.0"))
    )
    STATEMENT_TYPE_CLASSIFIER_API_KEY: str = os.getenv("STATEMENT_TYPE_CLASSIFIER_API_KEY", "")
    STATEMENT_TYPE_CLASSIFIER_MODEL: str = os.getenv("STATEMENT_TYPE_CLASSIFIER_MODEL", "")
    TEMPORAL_TYPE_CLASSIFIER_API_KEY: str = os.getenv("TEMPORAL_TYPE_CLASSIFIER_API_KEY", "")
    TEMPORAL_TYPE_CLASSIFIER_MODEL: str = os.getenv("TEMPORAL_TYPE_CLASSIFIER_MODEL", "")
    UNSOLVED_REFERENCE_CLASSIFIER_API_KEY: str = os.getenv("UNSOLVED_REFERENCE_CLASSIFIER_API_KEY", "")
    UNSOLVED_REFERENCE_CLASSIFIER_MODEL: str = os.getenv("UNSOLVED_REFERENCE_CLASSIFIER_MODEL", "")
    MEMORY_MESSAGE_MAX_CONTENT_CHARS: int = max(
        1, int(os.getenv("MEMORY_MESSAGE_MAX_CONTENT_CHARS", "12000"))
    )

    # 模型凭据加密（model_channels 信封主密钥；base64 32B，spec §8.1）
    MODEL_CREDENTIALS_KEY: str = os.getenv("MODEL_CREDENTIALS_KEY", "")

    # 渠道解析开关：off=纯旧路径 / prefer=v2 优先+旧兜底 / only=纯 v2
    # （off 档含 speedbear 绑定表旧读分支；开关与旧读路径退役推迟到 Task 19 旧表删除时评估）
    MODEL_CHANNEL_RESOLUTION: str = os.getenv("MODEL_CHANNEL_RESOLUTION", "prefer")

    # JWT Token Configuration
    # No default: a public fallback would let anyone sign tokens for known user ids.
    SECRET_KEY: str = _require_secret_key(os.getenv("SECRET_KEY"))
    ALGORITHM: str = "HS256"
    ACCESS_TOKEN_EXPIRE_MINUTES: int = int(os.getenv("ACCESS_TOKEN_EXPIRE_MINUTES", "30"))
    REFRESH_TOKEN_EXPIRE_DAYS: int = int(os.getenv("REFRESH_TOKEN_EXPIRE_DAYS", "7"))

    # Single Sign-On configuration
    ENABLE_SINGLE_SESSION: bool = os.getenv("ENABLE_SINGLE_SESSION", "false").lower() == "true"

    # SSO 免登配置
    SSO_TOKEN_EXPIRE_SECONDS: int = int(os.getenv("SSO_TOKEN_EXPIRE_SECONDS", "300"))
    SSO_TRUSTED_SOURCES_CONFIG: str = os.getenv("SSO_TRUSTED_SOURCES_CONFIG", "{}")

    # File Upload
    MAX_FILE_SIZE: int = int(os.getenv("MAX_FILE_SIZE", "52428800"))
    MAX_FILE_COUNT: int = int(os.getenv("MAX_FILE_COUNT", "20"))
    MAX_CHUNK_BATCH_SIZE: int = int(os.getenv("MAX_CHUNK_BATCH_SIZE", "8"))
    FILE_PATH: str = os.getenv("FILE_PATH", "/files")
    FILE_URL_EXPIRES: int = int(os.getenv("FILE_URL_EXPIRES", "3600"))

    # Skill Package（Agent Skills 标准包导入）
    SKILL_PACKAGE_INLINE_LIMIT: int = int(os.getenv("SKILL_PACKAGE_INLINE_LIMIT", str(2 * 1024 * 1024)))  # 单文件超限走对象存储
    SKILL_PACKAGE_MAX_FILES: int = int(os.getenv("SKILL_PACKAGE_MAX_FILES", "200"))
    SKILL_PACKAGE_MAX_SIZE: int = int(os.getenv("SKILL_PACKAGE_MAX_SIZE", str(100 * 1024 * 1024)))

    # Storage Configuration
    STORAGE_TYPE: str = os.getenv("STORAGE_TYPE", "local")

    # Aliyun OSS Configuration
    OSS_ENDPOINT: str = os.getenv("OSS_ENDPOINT", "")
    OSS_ACCESS_KEY_ID: str = os.getenv("OSS_ACCESS_KEY_ID", "")
    OSS_ACCESS_KEY_SECRET: str = os.getenv("OSS_ACCESS_KEY_SECRET", "")
    OSS_BUCKET_NAME: str = os.getenv("OSS_BUCKET_NAME", "")

    # AWS S3 Configuration
    S3_REGION: str = os.getenv("S3_REGION", "")
    S3_ACCESS_KEY_ID: str = os.getenv("S3_ACCESS_KEY_ID", "")
    S3_SECRET_ACCESS_KEY: str = os.getenv("S3_SECRET_ACCESS_KEY", "")
    S3_BUCKET_NAME: str = os.getenv("S3_BUCKET_NAME", "")
    S3_ENDPOINT_URL: str = os.getenv("S3_ENDPOINT_URL", "")

    # MinIO Configuration (required when STORAGE_TYPE=minio)
    # MinIO is a self-hosted S3-compatible object storage, ideal for development
    MINIO_ENDPOINT_URL: str = os.getenv("MINIO_ENDPOINT_URL", "")
    MINIO_ACCESS_KEY_ID: str = os.getenv("MINIO_ACCESS_KEY_ID", "")
    MINIO_SECRET_ACCESS_KEY: str = os.getenv("MINIO_SECRET_ACCESS_KEY", "")
    MINIO_BUCKET_NAME: str = os.getenv("MINIO_BUCKET_NAME", "")
    MINIO_REGION: str = os.getenv("MINIO_REGION", "")

    # VOLC ASR settings
    VOLC_APP_KEY: str = os.getenv("VOLC_APP_KEY", "")
    VOLC_ACCESS_KEY: str = os.getenv("VOLC_ACCESS_KEY", "")
    VOLC_SUBMIT_URL: str = os.getenv("VOLC_SUBMIT_URL", "https://openspeech.bytedance.com/api/v3/auc/bigmodel/submit")
    VOLC_QUERY_URL: str = os.getenv("VOLC_QUERY_URL", "https://openspeech.bytedance.com/api/v3/auc/bigmodel/query")

    # Langfuse configuration
    LANGFUSE_ENABLED: bool = os.getenv("LANGFUSE_ENABLED", "false").lower() == "true"
    LANGFUSE_PUBLIC_KEY: str = os.getenv("LANGFUSE_PUBLIC_KEY", "")
    LANGFUSE_SECRET_KEY: str = os.getenv("LANGFUSE_SECRET_KEY", "")
    LANGFUSE_HOST: str = os.getenv("LANGFUSE_HOST", "")

    # Server Configuration
    SERVER_IP: str = os.getenv("SERVER_IP", "127.0.0.1")
    FILE_LOCAL_SERVER_URL: str = os.getenv("FILE_LOCAL_SERVER_URL", "http://localhost:8000/api")

    # ========================================================================
    # Internal Configuration (not in .env, used by application code)
    # ========================================================================

    # Superuser settings (internal defaults)
    FIRST_SUPERUSER_EMAIL: str = os.getenv("FIRST_SUPERUSER_EMAIL", "admin@example.com")
    FIRST_SUPERUSER_USERNAME: str = os.getenv("FIRST_SUPERUSER_USERNAME", "admin")
    FIRST_SUPERUSER_PASSWORD: str = os.getenv("FIRST_SUPERUSER_PASSWORD", "admin_password")

    # Generic File Upload (internal)
    GENERIC_FILE_PATH: str = os.getenv("GENERIC_FILE_PATH", "/uploads")
    ENABLE_FILE_COMPRESSION: bool = os.getenv("ENABLE_FILE_COMPRESSION", "false").lower() == "true"
    ENABLE_VIRUS_SCAN: bool = os.getenv("ENABLE_VIRUS_SCAN", "false").lower() == "true"
    FILE_ACCESS_URL_PREFIX: str = os.getenv("FILE_ACCESS_URL_PREFIX", "http://localhost:8000/api/files")

    # Frontend URL for workspace invitations (internal)
    WEB_URL: str = os.getenv("WEB_URL", "http://localhost:3000")

    # CORS configuration (internal)
    CORS_ORIGINS: list[str] = [
        origin.strip()
        for origin in os.getenv("CORS_ORIGINS", "").split(",")
        if origin.strip()
    ]

    # Language Configuration
    # Supported values: "zh" (Chinese), "en" (English)
    # This controls the language used for memory summary titles and other generated content
    DEFAULT_LANGUAGE: str = os.getenv("DEFAULT_LANGUAGE", "zh")

    # ========================================================================
    # Internationalization (i18n) Configuration
    # ========================================================================
    # Default language for API responses
    I18N_DEFAULT_LANGUAGE: str = os.getenv("I18N_DEFAULT_LANGUAGE", "zh")
    
    # Supported languages (comma-separated)
    I18N_SUPPORTED_LANGUAGES: list[str] = [
        lang.strip().lower().split("-")[0]
        for lang in os.getenv("I18N_SUPPORTED_LANGUAGES", "zh,en").split(",")
        if lang.strip()
    ]
    
    # Core locales directory (community edition)
    # Use absolute path to work from any working directory
    I18N_CORE_LOCALES_DIR: str = os.getenv(
        "I18N_CORE_LOCALES_DIR",
        os.path.join(os.path.dirname(os.path.dirname(__file__)), "locales")
    )
    
    # Premium locales directory (enterprise edition, optional)
    I18N_PREMIUM_LOCALES_DIR: Optional[str] = os.getenv("I18N_PREMIUM_LOCALES_DIR", None)
    
    # Enable translation cache
    I18N_ENABLE_TRANSLATION_CACHE: bool = os.getenv("I18N_ENABLE_TRANSLATION_CACHE", "true").lower() == "true"
    
    # LRU cache size for hot translations
    I18N_LRU_CACHE_SIZE: int = int(os.getenv("I18N_LRU_CACHE_SIZE", "1000"))
    
    # Enable hot reload of translation files
    I18N_ENABLE_HOT_RELOAD: bool = os.getenv("I18N_ENABLE_HOT_RELOAD", "false").lower() == "true"
    
    # Fallback language when translation is missing
    I18N_FALLBACK_LANGUAGE: str = os.getenv("I18N_FALLBACK_LANGUAGE", "zh")
    
    # Log missing translations
    I18N_LOG_MISSING_TRANSLATIONS: bool = os.getenv("I18N_LOG_MISSING_TRANSLATIONS", "true").lower() == "true"

    # Logging settings
    LOG_LEVEL: str = os.getenv("LOG_LEVEL", "INFO")
    LOG_FORMAT: str = os.getenv("LOG_FORMAT", "%(asctime)s - [%(trace_id)s] -%(name)s - %(levelname)s - %(message)s")
    LOG_FILE_PATH: str = os.getenv("LOG_FILE_PATH", "logs/app.log")
    LOG_MAX_SIZE: int = int(os.getenv("LOG_MAX_SIZE", "10485760"))  # 10MB
    LOG_BACKUP_COUNT: int = int(os.getenv("LOG_BACKUP_COUNT", "5"))
    LOG_TO_CONSOLE: bool = os.getenv("LOG_TO_CONSOLE", "true").lower() == "true"
    LOG_TO_FILE: bool = os.getenv("LOG_TO_FILE", "true").lower() == "true"

    # Sensitive Data Filtering
    ENABLE_SENSITIVE_DATA_FILTER: bool = os.getenv("ENABLE_SENSITIVE_DATA_FILTER", "true").lower() == "true"

    # Memory Module Logging
    PROMPT_LOG_LEVEL: str = os.getenv("PROMPT_LOG_LEVEL", "INFO")
    ENABLE_TEMPLATE_LOGGING: bool = os.getenv("ENABLE_TEMPLATE_LOGGING", "false").lower() == "true"
    TIMING_LOG_FILE: str = os.getenv("TIMING_LOG_FILE", "logs/time.log")
    TIMING_LOG_TO_CONSOLE: bool = os.getenv("TIMING_LOG_TO_CONSOLE", "true").lower() == "true"
    AGENT_LOG_FILE: str = os.getenv("AGENT_LOG_FILE", "logs/agent_service.log")
    AGENT_LOG_MAX_SIZE: int = int(os.getenv("AGENT_LOG_MAX_SIZE", "5242880"))  # 5MB
    AGENT_LOG_BACKUP_COUNT: int = int(os.getenv("AGENT_LOG_BACKUP_COUNT", "20"))

    # Log Streaming Configuration
    LOG_STREAM_KEEPALIVE_INTERVAL: int = int(os.getenv("LOG_STREAM_KEEPALIVE_INTERVAL", "300"))  # 5 minutes
    LOG_STREAM_MAX_CONNECTIONS: int = int(os.getenv("LOG_STREAM_MAX_CONNECTIONS", "10"))
    LOG_STREAM_BUFFER_SIZE: int = int(os.getenv("LOG_STREAM_BUFFER_SIZE", "8192"))  # 8KB
    LOG_FILE_MAX_SIZE_MB: int = int(os.getenv("LOG_FILE_MAX_SIZE_MB", "10"))  # 10MB

    # Celery Task Scheduler Configuration
    # 每个 (task_name, user_id) 队列的最大待处理消息数，0 表示不限制
    SCHEDULER_MAX_QUEUE_LEN: int = int(os.getenv("SCHEDULER_MAX_QUEUE_LEN", "1000"))

    # Celery configuration (internal)
    # NOTE: 变量名不以 CELERY_ 开头，避免被 Celery CLI 的前缀匹配机制劫持
    # 详见 docs/celery-env-bug-report.md
    # 默认使用 Redis 作为 broker 和 backend，与业务缓存隔离
    # 如需使用 RabbitMQ，在 .env 中设置 CELERY_BROKER_URL=amqp://user:pass@host:5672/vhost
    REDIS_DB_CELERY_BROKER: int = int(os.getenv("REDIS_DB_CELERY_BROKER", "3"))
    REDIS_DB_CELERY_BACKEND: int = int(os.getenv("REDIS_DB_CELERY_BACKEND", "4"))

    # P1-W7 handover: application-service owns the workflow schedule scan once its
    # worker/beat are deployed. Set false to drop the monolith beat entry (the
    # task itself stays registered so an in-flight monolith worker can drain).
    ENABLE_MONOLITH_WORKFLOW_SCAN: bool = (
        os.getenv("ENABLE_MONOLITH_WORKFLOW_SCAN", "true").lower() == "true"
    )

    # 通知中心配置
    NOTIFICATION_REDIS_DB: int = int(os.getenv("NOTIFICATION_REDIS_DB", "8"))
    NOTIFICATION_SCAN_INTERVAL_SECONDS: int = int(os.getenv("NOTIFICATION_SCAN_INTERVAL_SECONDS", "60"))
    NOTIFICATION_HEARTBEAT_SECONDS: int = int(os.getenv("NOTIFICATION_HEARTBEAT_SECONDS", "25"))
    NOTIFICATION_MAX_SSE_PER_USER: int = int(os.getenv("NOTIFICATION_MAX_SSE_PER_USER", "3"))

    # SMTP Email Configuration
    SMTP_SERVER: str = os.getenv("SMTP_SERVER", "smtp.gmail.com")
    SMTP_PORT: int = int(os.getenv("SMTP_PORT", "587"))
    SMTP_USER: str = os.getenv("SMTP_USER", "")
    SMTP_PASSWORD: str = os.getenv("SMTP_PASSWORD", "")
    
    SANDBOX_URL: str = os.getenv("SANDBOX_URL", "")
    SANDBOX_API_KEY: str = os.getenv("SANDBOX_API_KEY", "redbear-sandbox")

    REFLECTION_INTERVAL_SECONDS: float = float(os.getenv("REFLECTION_INTERVAL_SECONDS", "300"))
    HEALTH_CHECK_SECONDS: float = float(os.getenv("HEALTH_CHECK_SECONDS", "600"))
    REFLECTION_INTERVAL_TIME: int = int(os.getenv("REFLECTION_INTERVAL_TIME", 30))

    # Celery Beat Schedule Configuration (定时任务执行频率)
    MEMORY_INCREMENT_HOUR: int = TypeAdapter(
        Annotated[int, Field(ge=0, le=23, description="cron hour [0, 23]")]
    ).validate_python(int(os.getenv("MEMORY_INCREMENT_HOUR", "2")))
    MEMORY_INCREMENT_MINUTE: int = TypeAdapter(
        Annotated[int, Field(ge=0, le=59, description="cron minute [0, 59]")]
    ).validate_python(int(os.getenv("MEMORY_INCREMENT_MINUTE", "0")))
    WORKSPACE_REFLECTION_INTERVAL_SECONDS: int = TypeAdapter(
        Annotated[int, Field(ge=1, description="reflection interval in seconds, must be >= 1")]
    ).validate_python(int(os.getenv("WORKSPACE_REFLECTION_INTERVAL_SECONDS", "30")))

    # memory cache regeneration 执行时间点（UTC 小时 0-23，默认 18 = 北京时间 2:00）
    MEMORY_CACHE_REGENERATION_HOUR: int = TypeAdapter(
        Annotated[int, Field(ge=0, le=23, description="memory cache regeneration cron hour [0, 23]")]
    ).validate_python(int(os.getenv("MEMORY_CACHE_REGENERATION_HOUR", "18")))
    MEMORY_CACHE_REGENERATION_MINUTE: int = TypeAdapter(
        Annotated[int, Field(ge=0, le=59, description="memory cache regeneration cron minute [0, 59]")]
    ).validate_python(int(os.getenv("MEMORY_CACHE_REGENERATION_MINUTE", "0")))
    # 工作空间记忆统计快照扫描时间（UTC，默认 17:00 = 北京时间次日 01:00）
    WORKSPACE_STATISTICS_SCAN_HOUR: int = TypeAdapter(
        Annotated[int, Field(ge=0, le=23, description="workspace statistics scan cron hour [0, 23]")]
    ).validate_python(int(os.getenv("WORKSPACE_STATISTICS_SCAN_HOUR", "17")))
    WORKSPACE_STATISTICS_SCAN_MINUTE: int = TypeAdapter(
        Annotated[int, Field(ge=0, le=59, description="workspace statistics scan cron minute [0, 59]")]
    ).validate_python(int(os.getenv("WORKSPACE_STATISTICS_SCAN_MINUTE", "0")))
    JOBS_USER_TAG_SCAN_ENABLED: bool = TypeAdapter(bool).validate_python(
        os.getenv("JOBS_USER_TAG_SCAN_ENABLED", "true")
    )
    # 用户名片 Tag 定时刷新时间（UTC，默认 18:30，北京时间次日 02:30）
    USER_TAG_REFRESH_HOUR: int = TypeAdapter(
        Annotated[int, Field(ge=0, le=23, description="user tag refresh cron hour [0, 23]")]
    ).validate_python(int(os.getenv("USER_TAG_REFRESH_HOUR", "18")))
    USER_TAG_REFRESH_MINUTE: int = TypeAdapter(
        Annotated[int, Field(ge=0, le=59, description="user tag refresh cron minute [0, 59]")]
    ).validate_python(int(os.getenv("USER_TAG_REFRESH_MINUTE", "30")))
    # AI 人格提取时间（UTC，默认 19:00 = 北京时间次日 03:00）
    AI_PERSONALITY_EXTRACTION_HOUR: int = TypeAdapter(
        Annotated[int, Field(ge=0, le=23, description="AI personality extraction cron hour [0, 23]")]
    ).validate_python(int(os.getenv("AI_PERSONALITY_EXTRACTION_HOUR", "19")))
    AI_PERSONALITY_EXTRACTION_MINUTE: int = TypeAdapter(
        Annotated[int, Field(ge=0, le=59, description="AI personality extraction cron minute [0, 59]")]
    ).validate_python(int(os.getenv("AI_PERSONALITY_EXTRACTION_MINUTE", "0")))
    # 洞察/摘要缓存刷新新鲜度窗口（小时）：缓存上次刷新距今 < 该值则本轮跳过（限频，避免频繁重算），默认 72
    MEMORY_CACHE_FRESH_HOURS: int = TypeAdapter(
        Annotated[int, Field(ge=1, description="insight/summary cache freshness window in hours, must be >= 1")]
    ).validate_python(int(os.getenv("MEMORY_CACHE_FRESH_HOURS", "72")))

    # forgetting cycle 执行时间点（UTC 小时 0-23，默认 18 = 北京时间 2:00）
    FORGETTING_CYCLE_HOUR: int = TypeAdapter(
        Annotated[int, Field(ge=0, le=23, description="forgetting cycle cron hour [0, 23]")]
    ).validate_python(int(os.getenv("FORGETTING_CYCLE_HOUR", "18")))
    FORGETTING_CYCLE_MINUTE: int = TypeAdapter(
        Annotated[int, Field(ge=0, le=59, description="forgetting cycle cron minute [0, 59]")]
    ).validate_python(int(os.getenv("FORGETTING_CYCLE_MINUTE", "0")))

    # scan-forget-candidates 定时任务扫描间隔（分钟）
    FORGET_SCAN_INTERVAL_MINUTES: int = TypeAdapter(
        Annotated[int, Field(ge=1, description="forget candidates scan interval in minutes, must be >= 1")]
    ).validate_python(int(os.getenv("FORGET_SCAN_INTERVAL_MINUTES", "5")))

    # 过期临时用户扫描时间（UTC，默认 17:00 = 北京时间次日 01:00）
    EXPIRED_END_USER_SCAN_HOUR: int = TypeAdapter(
        Annotated[int, Field(ge=0, le=23, description="expired end user scan cron hour (UTC) [0, 23]")]
    ).validate_python(int(os.getenv("EXPIRED_END_USER_SCAN_HOUR", "17")))
    EXPIRED_END_USER_SCAN_MINUTE: int = TypeAdapter(
        Annotated[int, Field(ge=0, le=59, description="expired end user scan cron minute [0, 59]")]
    ).validate_python(int(os.getenv("EXPIRED_END_USER_SCAN_MINUTE", "0")))

    JOBS_IMPLICIT_EMOTIONS_SCAN_ENABLED: bool = TypeAdapter(bool).validate_python(
        os.getenv("JOBS_IMPLICIT_EMOTIONS_SCAN_ENABLED", "true")
    )
    DASHBOARD_IMPLICIT_EMOTIONS_TARGET: Literal["api", "paused", "jobs"] = TypeAdapter(
        Literal["api", "paused", "jobs"]
    ).validate_python(os.getenv("DASHBOARD_IMPLICIT_EMOTIONS_TARGET", "jobs"))
    IMPLICIT_EMOTIONS_UPDATE_HOUR: int = int(os.getenv("IMPLICIT_EMOTIONS_UPDATE_HOUR", "2"))
    # implicit_emotions_update: 每天几分执行（分钟，0-59）
    IMPLICIT_EMOTIONS_UPDATE_MINUTE: int = int(os.getenv("IMPLICIT_EMOTIONS_UPDATE_MINUTE", "0"))  
    LAYER2_REFLECTION_INTERVAL_MINUTES: int = TypeAdapter(
        Annotated[int, Field(ge=1, description="Layer 2 reflection interval in minutes, must be >= 1")]
    ).validate_python(int(os.getenv("LAYER2_REFLECTION_INTERVAL_MINUTES", "10")))
    LAYER2_DEDUP_FULL_SCAN_HOUR: int = TypeAdapter(
        Annotated[int, Field(ge=0, le=23, description="Layer 2 dedup full scan hour, must be 0-23")]
    ).validate_python(int(os.getenv("LAYER2_DEDUP_FULL_SCAN_HOUR", "3")))
    # 反思/去重活跃度过滤：最近一次会话更新距今 >= 该小时数则跳过（仅对活跃用户反思）
    REFLECT_LAYER2_INACTIVE_HOURS: int = TypeAdapter(
        Annotated[int, Field(ge=1, description="Layer 2 inactivity filter in hours, must be >= 1")]
    ).validate_python(int(os.getenv("REFLECT_LAYER2_INACTIVE_HOURS", "36")))
    # 与 memory-jobs 共用迁移开关；上线前必须先发布所有消费者的双列读取。
    METADATA_MIGRATION_ENABLED: bool = os.getenv(
        "JOBS_METADATA_MIGRATION_ENABLED", "false"
    ).lower() in ("true", "1", "yes")
    METADATA_MIGRATION_TIMEOUT_SECONDS: int = TypeAdapter(
        Annotated[int, Field(ge=1)]
    ).validate_python(int(os.getenv("METADATA_MIGRATION_TIMEOUT_SECONDS", "60")))

    # Layer2 反思整轮总时间预算（秒）：高频 run() 与低频 _run_dedup_full_scan 共用。
    # 应用层动态预算熔断的上限；500 = Celery soft_time_limit 540 留 40s 框架余量。
    LAYER2_REFLECTION_BUDGET_SECONDS: int = TypeAdapter(
        Annotated[int, Field(ge=1, description="Layer 2 reflection total time budget in seconds")]
    ).validate_python(int(os.getenv("LAYER2_REFLECTION_BUDGET_SECONDS", "500")))

    # 反思失败用户重试：派发任务扫描间隔（分钟）。默认 10。
    # beat 注册需从 settings 读取，故放这里；其余重试策略常量在 retry_registry.py。
    REFLECTION_RETRY_SCAN_INTERVAL_MINUTES: int = int(os.getenv("REFLECTION_RETRY_SCAN_INTERVAL_MINUTES", "10"))
    # GDS 拓扑分数：扫描活跃用户（write_time<24h）派发计算的间隔（分钟）。默认 60。
    GDS_TOPOLOGY_SCAN_INTERVAL_MINUTES: int = TypeAdapter(
        Annotated[int, Field(ge=1, description="GDS topology score scan interval in minutes, must be >= 1")]
    ).validate_python(int(os.getenv("GDS_TOPOLOGY_SCAN_INTERVAL_MINUTES", "60")))
    GDS_TOPOLOGY_INFLIGHT_TTL_SEC: int = TypeAdapter(
        Annotated[int, Field(ge=1, description="GDS topology in-flight lock TTL in seconds, must be >= 1")]
    ).validate_python(int(os.getenv("GDS_TOPOLOGY_INFLIGHT_TTL_SEC", "86400")))
    GDS_TOPOLOGY_ACTIVE_HOURS: int = TypeAdapter(
        Annotated[int, Field(ge=1, description="GDS topology active window in hours, must be >= 1")]
    ).validate_python(int(os.getenv("GDS_TOPOLOGY_ACTIVE_HOURS", "2")))
    DRAFT_DATA_CLEAN_HOUR: int = TypeAdapter(
        Annotated[int, Field(ge=0, le=23, description="Draft data clean hour (UTC), 0-23. 16=Beijing 00:00")]
    ).validate_python(int(os.getenv("DRAFT_DATA_CLEAN_HOUR", "16")))
    # Storage Outbox：恰好三次原地重试，无延迟重试相关配置。
    # 扫描调度间隔（秒）：Celery beat 每隔该周期派发一轮投影任务，也用作任务过期时间。
    OUTBOX_SCAN_INTERVAL_SECONDS: int = TypeAdapter(
        Annotated[int, Field(ge=1, le=3600)]
    ).validate_python(int(os.getenv("OUTBOX_SCAN_INTERVAL_SECONDS", "5")))
    # 每轮投影任务最多认领并处理的事件数，单次消费容量上限。
    OUTBOX_BATCH_SIZE: int = TypeAdapter(
        Annotated[int, Field(ge=1, le=1000)]
    ).validate_python(int(os.getenv("OUTBOX_BATCH_SIZE", "100")))
    # 事件租约存活时长（秒）：认领后允许的最大处理窗口，超时则判定租约丢失并回收重投。
    OUTBOX_PROCESSING_TIMEOUT_SECONDS: int = TypeAdapter(
        Annotated[int, Field(ge=30, le=3600)]
    ).validate_python(int(os.getenv("OUTBOX_PROCESSING_TIMEOUT_SECONDS", "300")))
    # 已处理事件的保留天数：超过后由清理任务删除，用于历史回溯窗口。
    OUTBOX_RETENTION_DAYS: int = TypeAdapter(
        Annotated[int, Field(ge=1, le=3650)]
    ).validate_python(int(os.getenv("OUTBOX_RETENTION_DAYS", "30")))
    # 终态失败事件的保留天数：超过后由清理任务删除，给运维介入排查留出时间。
    OUTBOX_FAILED_RETENTION_DAYS: int = TypeAdapter(
        Annotated[int, Field(ge=1, le=3650)]
    ).validate_python(int(os.getenv("OUTBOX_FAILED_RETENTION_DAYS", "60")))
    # 每日清理任务触发的 UTC 小时（0-23）；18 UTC = 北京时间次日 02:00。
    OUTBOX_CLEANUP_HOUR: int = TypeAdapter(
        Annotated[int, Field(ge=0, le=23)]
    ).validate_python(int(os.getenv("OUTBOX_CLEANUP_HOUR", "18")))
    # 落库错误信息最大字符长度：超出截断，避免大异常文本撑爆事件行与日志。
    OUTBOX_ERROR_MAX_LENGTH: int = TypeAdapter(
        Annotated[int, Field(ge=64, le=16384)]
    ).validate_python(int(os.getenv("OUTBOX_ERROR_MAX_LENGTH", "4096")))
    # Memory Module Configuration (internal)
    
    MEMORY_OUTPUT_DIR: str = os.getenv("MEMORY_OUTPUT_DIR", "logs/memory-output")
    MEMORY_CONFIG_DIR: str = os.getenv("MEMORY_CONFIG_DIR", "app/core/memory")

    # Tool Management Configuration
    TOOL_CONFIG_DIR: str = os.getenv("TOOL_CONFIG_DIR", "app/core/tools")
    TOOL_EXECUTION_TIMEOUT: int = int(os.getenv("TOOL_EXECUTION_TIMEOUT", "60"))
    TOOL_MAX_CONCURRENCY: int = int(os.getenv("TOOL_MAX_CONCURRENCY", "10"))
    ENABLE_TOOL_MANAGEMENT: bool = os.getenv("ENABLE_TOOL_MANAGEMENT", "true").lower() == "true"

    # official environment system version
    SYSTEM_VERSION: str = os.getenv("SYSTEM_VERSION", "v0.2.1")

    # workflow config
    WORKFLOW_IMPORT_CACHE_TIMEOUT: int = int(os.getenv("WORKFLOW_IMPORT_CACHE_TIMEOUT", 1800))
    WORKFLOW_NODE_TIMEOUT: int = int(os.getenv("WORKFLOW_NODE_TIMEOUT", 600))

    # workflow_node_executions 保留策略开关。
    # 开启后该表只保留「最近一次」记录：
    #   - 完整工作流：同 app_id + workflow_config_id 下按执行开始时间最近 1 次的全部节点行
    #     （包括 waiting_human；较旧人工介入执行恢复时也不会覆盖更新执行）
    #   - 单节点调试：同 app_id + workflow_config_id + node_id 下最近 1 条
    # 历史明细的权威数据源是 workflow_executions.output_data["node_outputs"]，不受影响。
    WORKFLOW_NODE_EXECUTION_RETENTION_ENABLED: bool = os.getenv(
        "WORKFLOW_NODE_EXECUTION_RETENTION_ENABLED", "true"
    ).lower() == "true"

    # ========================================================================
    # General Ontology Type Configuration
    # ========================================================================
    # 通用本体文件路径列表（逗号分隔）
    GENERAL_ONTOLOGY_FILES: str = os.getenv("GENERAL_ONTOLOGY_FILES", "api/app/core/memory/ontology_services/General_purpose_entity.ttl")

    # 是否启用通用本体类型功能
    ENABLE_GENERAL_ONTOLOGY_TYPES: bool = os.getenv("ENABLE_GENERAL_ONTOLOGY_TYPES", "true").lower() == "true"

    # Prompt 中最大类型数量
    MAX_ONTOLOGY_TYPES_IN_PROMPT: int = int(os.getenv("MAX_ONTOLOGY_TYPES_IN_PROMPT", "50"))

    # 核心通用类型列表（逗号分隔）—— 与 ontology.md Entity Ontology 保持一致的 13 类
    CORE_GENERAL_TYPES: str = os.getenv(
        "CORE_GENERAL_TYPES",
        "生命体,组织,群体,角色职业,地点设施,物品设备,软件平台,识别联系信息,"
        "文档媒体,知识能力,偏好习惯,具体目标,称呼别名"
    )

    # 实验模式开关（允许通过 API 动态切换本体配置）
    ONTOLOGY_EXPERIMENT_MODE: bool = os.getenv("ONTOLOGY_EXPERIMENT_MODE", "true").lower() == "true"

    # ========================================================================
    # Context Engine History Configuration
    # ========================================================================
    # context engine的agent历史消息条数上限
    AGENT_MAX_HISTORY: int = int(os.getenv("AGENT_MAX_HISTORY", 20))

    # ========================================================================
    # Model Usage Metering (M4，spec §13)
    # ========================================================================
    # least-used 选路负载窗口（分钟）：model_usage_records 按 channel_id 滚动聚合
    MODEL_USAGE_LOAD_WINDOW_MINUTES: int = int(
        os.getenv("MODEL_USAGE_LOAD_WINDOW_MINUTES", "15")
    )
    # least-used 选路开关（默认开；关闭退化为 priority desc → created_at asc）
    MODEL_USAGE_LEAST_USED_ENABLED: bool = (
        os.getenv("MODEL_USAGE_LEAST_USED_ENABLED", "true").lower() == "true"
    )
    # 消费积压告警阈值（xlen / xpending 超此值记 warning）
    MODEL_USAGE_BACKLOG_WARN: int = int(os.getenv("MODEL_USAGE_BACKLOG_WARN", "50000"))
    # 网关告警评估 beat 周期（秒，B9）：宿主消费组读 model:usage 喂企业告警插件；
    # 社区版无 premium 插件时不排期
    MODEL_USAGE_ALERT_INTERVAL_SECONDS: int = int(
        os.getenv("MODEL_USAGE_ALERT_INTERVAL_SECONDS", "30")
    )

    def get_memory_output_path(self, filename: str = "") -> str:
        """
        Get the full path for memory module output files.
        
        Args:
            filename: Optional filename to append to the output directory
            
        Returns:
            Full path to the output file or directory
        """
        base_path = Path(self.MEMORY_OUTPUT_DIR)
        if filename:
            return str(base_path / filename)
        return str(base_path)

    def ensure_memory_output_dir(self) -> None:
        """
        Ensure the memory output directory exists.
        Creates the directory if it doesn't exist.
        """
        output_dir = Path(self.MEMORY_OUTPUT_DIR)
        output_dir.mkdir(parents=True, exist_ok=True)


settings = Settings()
