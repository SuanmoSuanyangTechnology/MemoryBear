"""Validated configuration contracts for the application service."""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import quote_plus

from pydantic import AliasChoices, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

# Values that shipped in the repository (docs, templates, old code defaults).
# They are public, so accepting them would make share-token forgery trivial.
# Keep this list in sync with the monolith and the other services sharing SECRET_KEY.
_PLACEHOLDER_SECRET_KEYS = frozenset(
    {
        "a_default_secret_key_that_is_long_and_random",
        "your-secret-key-here",
        "your-secret-key-here-generate-with-openssl-rand-hex-32",
    }
)


def _validate_secret_key(value: SecretStr) -> SecretStr:
    """Return a deployment-unique SECRET_KEY or fail startup."""

    raw = value.get_secret_value().strip()
    if not raw:
        raise ValueError(
            "SECRET_KEY is not set; generate one with `openssl rand -hex 32` "
            "and configure it for this deployment"
        )
    if raw in _PLACEHOLDER_SECRET_KEYS:
        raise ValueError(
            "SECRET_KEY is a published placeholder; generate a unique value with "
            "`openssl rand -hex 32` and rotate any deployment that used it"
        )
    if len(raw.encode("utf-8")) < 32:
        raise ValueError(
            "SECRET_KEY must be at least 32 bytes; generate one with "
            "`openssl rand -hex 32`"
        )
    return SecretStr(raw)


class AppServiceSettings(BaseSettings):
    """Immutable settings constructed only from the bootstrap merge."""

    model_config = SettingsConfigDict(
        case_sensitive=False,
        extra="ignore",
        frozen=True,
        populate_by_name=True,
    )

    service_name: Literal["application-service"] = "application-service"

    # Shared environment variables
    deployment_mode: str = Field(default="community", validation_alias="DEPLOYMENT_MODE")
    environment: str = Field(default="development", validation_alias="ENVIRONMENT")
    enable_sensitive_data_filter: bool = Field(
        default=True,
        validation_alias="ENABLE_SENSITIVE_DATA_FILTER",
    )
    i18n_default_language: str = Field(default="zh", validation_alias="I18N_DEFAULT_LANGUAGE")
    # Read budget for in-process model probes; mirrors the host `settings.LLM_TIMEOUT`.
    llm_timeout: float = Field(default=120.0, gt=0, validation_alias="LLM_TIMEOUT")
    # 探活连接建立的独立预算（秒）：快速暴露地址不可达，同时允许慢网关
    model_validation_connect_timeout: float = Field(
        default=10.0,
        gt=0,
        validation_alias="MODEL_VALIDATION_CONNECT_TIMEOUT",
    )
    # Caps FileUploadConfig.max_file_count in the app feature schemas; the host
    # validator reads the monolith `settings.MAX_FILE_COUNT` (same env name).
    max_file_count: int = Field(default=20, ge=1, validation_alias="MAX_FILE_COUNT")
    # DSL export metadata version (host `settings.SYSTEM_VERSION`); same env
    # name and default as the monolith.
    system_version: str = Field(default="v0.2.1", validation_alias="SYSTEM_VERSION")
    # TTL of the staged workflow-import payload in the shared Redis (host
    # `settings.WORKFLOW_IMPORT_CACHE_TIMEOUT`); same env name and default.
    workflow_import_cache_timeout: int = Field(
        default=1800, ge=1, validation_alias="WORKFLOW_IMPORT_CACHE_TIMEOUT"
    )
    # Base URL used to rebuild local file URLs for resolved workflow variable
    # defaults; same env name and default as the monolith settings.
    file_local_server_url: str = Field(
        default="http://localhost:8000/api",
        validation_alias="FILE_LOCAL_SERVER_URL",
    )
    # Per-node execution timeout of the workflow runtime (host
    # `settings.WORKFLOW_NODE_TIMEOUT`); same env name and default.
    workflow_node_timeout: int = Field(
        default=600, ge=1, validation_alias="WORKFLOW_NODE_TIMEOUT"
    )
    # Largest file the workflow runtime accepts for download/processing (host
    # `settings.MAX_FILE_SIZE`); same env name and default.
    max_file_size: int = Field(
        default=52428800, ge=1, validation_alias="MAX_FILE_SIZE"
    )
    max_file_count: int = Field(
        default=20, ge=1, validation_alias="MAX_FILE_COUNT"
    )
    # Sandbox HTTP API used by the code node (host `settings.SANDBOX_URL` /
    # `SANDBOX_API_KEY`); an empty URL fails the code node closed.
    sandbox_url: str = Field(default="", validation_alias="SANDBOX_URL")
    sandbox_api_key: SecretStr = Field(
        default=SecretStr("redbear-sandbox"), validation_alias="SANDBOX_API_KEY"
    )
    # Independent sandbox service (core/sandbox-service), unrelated to
    # `sandbox_url` above (legacy code-node sandbox). Consumed by the
    # code-interpreter / terminal / sandbox-file builtin tools; disabling it
    # makes those tools return an explicit "not enabled" error.
    enable_sandbox_service: bool = Field(
        default=False, validation_alias="ENABLE_SANDBOX_SERVICE"
    )
    sandbox_service_base_url: str = Field(
        default="", validation_alias="SANDBOX_SERVICE_BASE_URL"
    )
    # Must match sandbox-service `SANDBOX_API_TOKEN` (at least 16 characters).
    sandbox_service_api_token: SecretStr = Field(
        default=SecretStr(""), validation_alias="SANDBOX_SERVICE_API_TOKEN"
    )
    sandbox_service_connect_timeout_seconds: float = Field(
        default=5.0, gt=0, validation_alias="SANDBOX_SERVICE_CONNECT_TIMEOUT_SECONDS"
    )
    sandbox_service_pool_timeout_seconds: float = Field(
        default=5.0, gt=0, validation_alias="SANDBOX_SERVICE_POOL_TIMEOUT_SECONDS"
    )
    # Server-side hard cap is 300s per execution, plus queuing / first-instance
    # creation headroom.
    sandbox_service_read_timeout_seconds: float = Field(
        default=330.0, gt=0, validation_alias="SANDBOX_SERVICE_READ_TIMEOUT_SECONDS"
    )
    sandbox_service_write_timeout_seconds: float = Field(
        default=30.0, gt=0, validation_alias="SANDBOX_SERVICE_WRITE_TIMEOUT_SECONDS"
    )
    sandbox_service_max_connections: int = Field(
        default=100, ge=1, validation_alias="SANDBOX_SERVICE_MAX_CONNECTIONS"
    )
    sandbox_service_health_timeout_seconds: float = Field(
        default=3.0, gt=0, validation_alias="SANDBOX_SERVICE_HEALTH_TIMEOUT_SECONDS"
    )
    # Artifact egress / user-file ingress limits, enforced here (never by the
    # sandbox): per-file cap, per-call cumulative cap, extension allow-list
    # (comma separated, case-insensitive, leading dot).
    sandbox_file_max_bytes: int = Field(
        default=100 * 1024 * 1024, ge=1, validation_alias="SANDBOX_FILE_MAX_BYTES"
    )
    sandbox_file_max_total_bytes: int = Field(
        default=200 * 1024 * 1024, ge=1, validation_alias="SANDBOX_FILE_MAX_TOTAL_BYTES"
    )
    sandbox_file_allowed_extensions: str = Field(
        default=(
            ".pptx,.docx,.xlsx,.pdf,.csv,.txt,.md,.json,"
            ".png,.jpg,.jpeg,.gif,.webp,.svg,.zip,.ppt,.doc,.xls"
        ),
        validation_alias="SANDBOX_FILE_ALLOWED_EXTENSIONS",
    )
    # ---- Agent Skills standard packages (design doc §14) ----
    # Single-file inline ceiling; larger or binary files go to object storage.
    skill_package_inline_limit: int = Field(
        default=2 * 1024 * 1024, ge=1, validation_alias="SKILL_PACKAGE_INLINE_LIMIT"
    )
    # A real community bundle (many skills, each with references/scripts) easily
    # exceeds a few hundred files; the total-size cap below is the real guard.
    skill_package_max_files: int = Field(
        default=2000, ge=1, validation_alias="SKILL_PACKAGE_MAX_FILES"
    )
    skill_package_max_size: int = Field(
        default=100 * 1024 * 1024, ge=1, validation_alias="SKILL_PACKAGE_MAX_SIZE"
    )
    # read_skill / discovery index budgets.
    skill_read_max_chars: int = Field(
        default=16000, ge=1, validation_alias="SKILL_READ_MAX_CHARS"
    )
    # 详情页内联正文的展示上限（**字符**，不是字节）。技能包单个文件可以很大，
    # 详情是同步接口，全文下发会让响应体失控；超过就截断并给 `truncated=true`，
    # 前端据此提示「已截断」，而不是把半截内容当成完整正文。
    # 与 `skill_read_max_chars` 同值同口径：详情展示与运行时读取看到的是同一段长度。
    skill_detail_inline_max_chars: int = Field(
        default=16000, ge=1, validation_alias="SKILL_DETAIL_INLINE_MAX_CHARS"
    )
    skill_desc_index_chars: int = Field(
        default=200, ge=1, validation_alias="SKILL_DESC_INDEX_CHARS"
    )
    # URL import guard (SSRF face): https-only + host allow-list + timeout/size caps.
    skill_import_url_hosts: str = Field(
        default="github.com,codeload.github.com", validation_alias="SKILL_IMPORT_URL_HOSTS"
    )
    skill_import_url_timeout: float = Field(
        default=15.0, gt=0, validation_alias="SKILL_IMPORT_URL_TIMEOUT"
    )
    skill_import_url_max_bytes: int = Field(
        default=20 * 1024 * 1024, ge=1, validation_alias="SKILL_IMPORT_URL_MAX_BYTES"
    )
    # Follow the process proxy env (HTTP(S)_PROXY) for the public GitHub fetch.
    # Default off keeps the SSRF face unchanged (an env proxy must be opt-in);
    # deployments whose egress requires a proxy set this to true.
    skill_import_url_trust_env: bool = Field(
        default=False, validation_alias="SKILL_IMPORT_URL_TRUST_ENV"
    )
    # Upper bound on the members one plugin folder may carry (§7.8 rule 7).
    skill_plugin_max_members: int = Field(
        default=50, ge=1, validation_alias="SKILL_PLUGIN_MAX_MEMBERS"
    )
    # Max calls of each single tool within one Agent run. One knob for every
    # Agent kind (agent app, sub-agent, cluster supervisor, workflow agent node).
    agent_tool_call_limit: int = Field(
        default=5, ge=1, le=100, validation_alias="AGENT_TOOL_CALL_LIMIT"
    )
    db_host: str = Field(default="127.0.0.1", validation_alias="DB_HOST")
    db_port: int = Field(default=5432, ge=1, le=65535, validation_alias="DB_PORT")
    db_user: str = Field(default="postgres", validation_alias="DB_USER")
    db_password: SecretStr = Field(default=SecretStr("password"), validation_alias="DB_PASSWORD")
    db_name: str = Field(default="redbear-mem", validation_alias="DB_NAME")
    redis_host: str = Field(default="127.0.0.1", validation_alias="REDIS_HOST")
    redis_port: int = Field(default=6379, ge=1, le=65535, validation_alias="REDIS_PORT")
    redis_password: SecretStr = Field(default=SecretStr(""), validation_alias="REDIS_PASSWORD")
    # Must match the host api's Redis DB: acl:rules (identity-written) is read
    # from the shared database.
    redis_db: int = Field(default=0, ge=0, validation_alias="REDIS_DB")
    # Usage-event stream key. Leave empty to derive ``model:usage:<DB_NAME>`` so
    # deployments that share one Redis but own separate databases consume only
    # their own events; set explicitly only when those deployments share a
    # database name as well.
    model_usage_stream: str = Field(default="", validation_alias="MODEL_USAGE_STREAM")
    # Celery broker/result storage. Empty URLs fall back to Redis DB 3 (broker)
    # and DB 4 (backend) - the same databases the monolith uses, so both sides
    # of the handover share one broker. CELERY_BROKER_URL /
    # CELERY_RESULT_BACKEND accept full URLs (e.g. amqp://...) as overrides.
    # Never use BROKER_URL / RESULT_BACKEND / CELERY_BROKER / CELERY_BACKEND:
    # those names are hijacked by the Celery CLI.
    celery_broker_url: str = Field(default="", validation_alias="CELERY_BROKER_URL")
    celery_result_backend: str = Field(
        default="", validation_alias="CELERY_RESULT_BACKEND"
    )
    celery_broker_db: int = Field(
        default=3, ge=0, validation_alias="REDIS_DB_CELERY_BROKER"
    )
    celery_result_db: int = Field(
        default=4, ge=0, validation_alias="REDIS_DB_CELERY_BACKEND"
    )

    # Application service environment variables
    application_service_host: str = Field(
        default="0.0.0.0", validation_alias="APPLICATION_SERVICE_HOST"
    )
    application_service_port: int = Field(
        default=8080,
        ge=1,
        le=65535,
        validation_alias="APPLICATION_SERVICE_PORT",
    )
    application_service_log_level: str = Field(
        default="INFO",
        validation_alias="APPLICATION_SERVICE_LOG_LEVEL",
    )
    application_service_log_format: str = Field(
        default="text",
        validation_alias="APPLICATION_SERVICE_LOG_FORMAT",
    )
    application_service_db_pool_size: int = Field(
        default=20,
        ge=1,
        validation_alias="APPLICATION_SERVICE_DB_POOL_SIZE",
    )
    application_service_db_max_overflow: int = Field(
        default=10,
        ge=0,
        validation_alias="APPLICATION_SERVICE_DB_MAX_OVERFLOW",
    )
    application_service_db_pool_recycle: int = Field(
        default=1800,
        ge=1,
        validation_alias="APPLICATION_SERVICE_DB_POOL_RECYCLE",
    )
    application_service_db_pool_timeout: int = Field(
        default=30,
        ge=1,
        validation_alias="APPLICATION_SERVICE_DB_POOL_TIMEOUT",
    )
    application_service_db_pool_pre_ping: bool = Field(
        default=True,
        validation_alias="APPLICATION_SERVICE_DB_POOL_PRE_PING",
    )
    application_service_db_statement_timeout_ms: int = Field(
        default=60000,
        ge=1,
        validation_alias="APPLICATION_SERVICE_DB_STATEMENT_TIMEOUT_MS",
    )
    application_service_redis_pool_size: int = Field(
        default=50,
        ge=1,
        validation_alias="APPLICATION_SERVICE_REDIS_POOL_SIZE",
    )
    application_service_health_probe_timeout_seconds: float = Field(
        default=1.0,
        gt=0,
        validation_alias="APPLICATION_SERVICE_HEALTH_PROBE_TIMEOUT_SECONDS",
    )
    application_service_chat_db_acquire_timeout_seconds: float = Field(
        default=3.0,
        gt=0,
        validation_alias="APPLICATION_SERVICE_CHAT_DB_ACQUIRE_TIMEOUT_SECONDS",
    )
    # Key namespace of this service's own Redis entries (the instance is shared
    # with the monolith's Celery broker and cache during the coexistence period).
    application_service_redis_key_prefix: str = Field(
        default="app:",
        validation_alias="APPLICATION_SERVICE_REDIS_KEY_PREFIX",
    )

    # SSE contract: the service must finish or heartbeat strictly before the
    # upstream idle close; the gateway cuts idle streams at 300s, so both
    # counters stay far below it. Contract only for now; no SSE endpoint
    # exists yet.
    application_service_sse_idle_timeout_seconds: float = Field(
        default=90.0,
        gt=0,
        validation_alias="APPLICATION_SERVICE_SSE_IDLE_TIMEOUT_SECONDS",
    )
    application_service_sse_heartbeat_interval_seconds: float = Field(
        default=30.0,
        gt=0,
        validation_alias="APPLICATION_SERVICE_SSE_HEARTBEAT_INTERVAL_SECONDS",
    )

    # LangGraph checkpoint store (host `settings.LANGGRAPH_CHECKPOINT_*`); the
    # checkpoint Redis DB falls back to the shared REDIS_DB when unset.
    langgraph_checkpoint_backend: str = Field(
        default="redis", validation_alias="LANGGRAPH_CHECKPOINT_BACKEND"
    )
    langgraph_checkpoint_redis_db: int | None = Field(
        default=None, ge=0, validation_alias="LANGGRAPH_CHECKPOINT_REDIS_DB"
    )
    langgraph_checkpoint_pool_size: int = Field(
        default=20, ge=1, validation_alias="LANGGRAPH_CHECKPOINT_POOL_SIZE"
    )
    langgraph_checkpoint_ttl: int = Field(
        default=7 * 24 * 3600, ge=1, validation_alias="LANGGRAPH_CHECKPOINT_TTL"
    )

    # Internal-face auth: direct (community default, trusts the X-App-* identity
    # headers injected by the gateway after credential termination + NetworkPolicy);
    # gateway (enterprise, internal-token verification through the private
    # enterprise-extensions package).
    application_service_auth_mode: Literal["direct", "gateway"] = Field(
        default="direct",
        validation_alias="APPLICATION_SERVICE_AUTH_MODE",
    )
    application_service_internal_name: str = Field(
        default="application-service",
        validation_alias="APPLICATION_SERVICE_INTERNAL_NAME",
    )
    application_service_jwks_url: str | None = Field(
        default=None,
        validation_alias="APPLICATION_SERVICE_JWKS_URL",
    )
    # ACL rule key and hot-reload channel. Empty derives
    # acl:rules:<DB_NAME> / acl:rules:changed:<DB_NAME> to match identity's
    # write side; deployments sharing one Redis but owning separate databases
    # stay isolated (pub/sub channels are global across logical DBs).
    acl_rules_key: str = Field(default="", validation_alias="ACL_RULES_KEY")
    acl_rules_changed_channel: str = Field(
        default="",
        validation_alias="ACL_RULES_CHANGED_CHANNEL",
    )

    # Community market integration. disabled = community build (6020); gateway =
    # enterprise build using the private enterprise-extensions HTTP client.
    application_service_market_mode: Literal["disabled", "gateway"] = Field(
        default="disabled",
        validation_alias="APPLICATION_SERVICE_MARKET_MODE",
    )
    market_service_base_url: str = Field(
        default="",
        validation_alias="MARKET_SERVICE_BASE_URL",
    )
    market_service_internal_token: SecretStr = Field(
        default=SecretStr(""),
        validation_alias="MARKET_SERVICE_INTERNAL_TOKEN",
    )
    market_service_connect_timeout_seconds: float = Field(
        default=3.0, gt=0, validation_alias="MARKET_SERVICE_CONNECT_TIMEOUT_SECONDS"
    )
    market_service_read_timeout_seconds: float = Field(
        default=3.0, gt=0, validation_alias="MARKET_SERVICE_READ_TIMEOUT_SECONDS"
    )
    market_service_bundle_read_timeout_seconds: float = Field(
        default=30.0, gt=0, validation_alias="MARKET_SERVICE_BUNDLE_READ_TIMEOUT_SECONDS"
    )
    market_service_write_timeout_seconds: float = Field(
        default=10.0, gt=0, validation_alias="MARKET_SERVICE_WRITE_TIMEOUT_SECONDS"
    )
    market_service_status_cache_ttl_seconds: int = Field(
        default=30, ge=1, validation_alias="MARKET_SERVICE_STATUS_CACHE_TTL_SECONDS"
    )
    market_service_circuit_failure_threshold: int = Field(
        default=5, ge=1, validation_alias="MARKET_SERVICE_CIRCUIT_FAILURE_THRESHOLD"
    )
    market_service_circuit_reset_seconds: float = Field(
        default=30.0, gt=0, validation_alias="MARKET_SERVICE_CIRCUIT_RESET_SECONDS"
    )
    # Operator import preview (`content_preview`, interface doc §5.12): per-file
    # cap applies first, then the remaining total budget (UTF-8 boundary truncation).
    market_operator_import_content_max_file_bytes: int = Field(
        default=131072,
        gt=0,
        validation_alias="MARKET_OPERATOR_IMPORT_CONTENT_MAX_FILE_BYTES",
    )
    market_operator_import_content_max_total_bytes: int = Field(
        default=1048576,
        gt=0,
        validation_alias="MARKET_OPERATOR_IMPORT_CONTENT_MAX_TOTAL_BYTES",
    )
    # Independent file service (core/file-service) internal API. An empty base
    # URL or service token fails the upload paths closed at call time; the
    # dependency is runtime-only, so startup is not gated on it.
    file_service_base_url: str = Field(
        default="",
        validation_alias="FILE_SERVICE_BASE_URL",
    )
    file_service_internal_token: SecretStr = Field(
        default=SecretStr(""),
        validation_alias="FILE_SERVICE_INTERNAL_TOKEN",
    )
    # Operator MCP availability probes (interface doc §8.8): loopback, link-local,
    # metadata and unspecified targets are always rejected; private ranges are
    # rejected unless listed here. Comma-separated CIDRs; empty means deny all
    # private ranges.
    mcp_test_allowed_cidrs: str = Field(
        default="", validation_alias="MCP_TEST_ALLOWED_CIDRS"
    )

    # East-west write face of memory-profile (end-user merge). The merge owns
    # the memory write locks and every derived memory artifact, so it must run
    # there; same env names and defaults as the monolith's outbound client. An
    # empty base URL fails the merge path closed at call time.
    memory_profile_base_url: str = Field(
        default="",
        validation_alias="MEMORY_PROFILE_BASE_URL",
    )
    memory_profile_connect_timeout_seconds: float = Field(
        default=5.0, gt=0, validation_alias="MEMORY_PROFILE_CONNECT_TIMEOUT_SECONDS"
    )
    memory_profile_pool_timeout_seconds: float = Field(
        default=5.0, gt=0, validation_alias="MEMORY_PROFILE_POOL_TIMEOUT_SECONDS"
    )
    memory_profile_read_timeout_seconds: float = Field(
        default=120.0, gt=0, validation_alias="MEMORY_PROFILE_READ_TIMEOUT_SECONDS"
    )
    memory_profile_write_timeout_seconds: float = Field(
        default=600.0, gt=0, validation_alias="MEMORY_PROFILE_WRITE_TIMEOUT_SECONDS"
    )
    # East-west face of memory-enterprise (ontology bindings + emotion reply
    # policies). Community deployments run without this service; an empty base
    # URL keeps the enterprise plugins unregistered and the open-source
    # defaults in effect. The scoped token is the only credential this service
    # holds: memory-enterprise admits it on the app-service routes and nowhere
    # else.
    memory_enterprise_base_url: str = Field(
        default="",
        validation_alias="MEMORY_ENTERPRISE_BASE_URL",
    )
    memory_enterprise_application_service_token: SecretStr = Field(
        default=SecretStr(""),
        validation_alias="MEMORY_ENTERPRISE_APPLICATION_SERVICE_TOKEN",
    )
    memory_enterprise_connect_timeout_seconds: float = Field(
        default=5.0, gt=0, validation_alias="MEMORY_ENTERPRISE_CONNECT_TIMEOUT_SECONDS"
    )
    memory_enterprise_read_timeout_seconds: float = Field(
        default=30.0, gt=0, validation_alias="MEMORY_ENTERPRISE_READ_TIMEOUT_SECONDS"
    )
    memory_enterprise_write_timeout_seconds: float = Field(
        default=30.0, gt=0, validation_alias="MEMORY_ENTERPRISE_WRITE_TIMEOUT_SECONDS"
    )
    # East-west direct dependency on model-service (annotation embeddings),
    # never routed through the gateway; same env name as the monolith's
    # outbound knob. Unset or unreachable degrades annotation writes to a
    # missing vector (the monolith's behavior when the model call fails).
    model_service_base_url: str | None = Field(
        default=None,
        validation_alias="MODEL_SERVICE_BASE_URL",
    )
    # East-west read of the home-page version card (ops-service owns
    # version_notes). Unset or unreachable degrades to SYSTEM_VERSION with
    # empty structured intros — the monolith's last-resort fallback.
    ops_service_base_url: str = Field(
        default="",
        validation_alias="OPS_SERVICE_BASE_URL",
    )
    ops_service_connect_timeout_seconds: float = Field(
        default=2.0, gt=0, validation_alias="OPS_SERVICE_CONNECT_TIMEOUT_SECONDS"
    )
    ops_service_read_timeout_seconds: float = Field(
        default=5.0, gt=0, validation_alias="OPS_SERVICE_READ_TIMEOUT_SECONDS"
    )
    # gRPC server (same process as FastAPI; --loop asyncio is mandatory because
    # grpc.aio cannot run on uvloop). Port 0 binds an ephemeral port in tests.
    grpc_server_enabled: bool = Field(
        default=False, validation_alias="GRPC_SERVER_ENABLED"
    )
    grpc_port: int = Field(default=9090, ge=0, le=65535, validation_alias="GRPC_PORT")
    grpc_max_message_bytes: int = Field(
        default=67108864, gt=0, validation_alias="GRPC_MAX_MESSAGE_BYTES"
    )
    grpc_keepalive_time_ms: int = Field(
        default=30000, gt=0, validation_alias="GRPC_KEEPALIVE_TIME_MS"
    )
    grpc_keepalive_timeout_ms: int = Field(
        default=10000, gt=0, validation_alias="GRPC_KEEPALIVE_TIMEOUT_MS"
    )
    grpc_max_concurrent_rpcs: int = Field(
        default=512, gt=0, validation_alias="GRPC_MAX_CONCURRENT_RPCS"
    )
    grpc_shutdown_grace_s: int = Field(
        default=20, ge=0, validation_alias="GRPC_SHUTDOWN_GRACE_S"
    )

    # East-west clients to mem-knowledge (KB retrieval face) and model-service
    # (runtime invocation face); same env names and defaults as the monolith
    # settings. Unset or unreachable clients fail the ported call sites closed.
    enable_mem_knowledge: bool = Field(
        default=False, validation_alias="ENABLE_MEM_KNOWLEDGE"
    )
    mem_knowledge_base_url: str = Field(default="", validation_alias="MEM_KNOWLEDGE_BASE_URL")
    mem_knowledge_connect_timeout_seconds: float = Field(
        default=5.0, gt=0, validation_alias="MEM_KNOWLEDGE_CONNECT_TIMEOUT_SECONDS"
    )
    mem_knowledge_pool_timeout_seconds: float = Field(
        default=5.0, gt=0, validation_alias="MEM_KNOWLEDGE_POOL_TIMEOUT_SECONDS"
    )
    mem_knowledge_read_timeout_seconds: float = Field(
        default=120.0, gt=0, validation_alias="MEM_KNOWLEDGE_READ_TIMEOUT_SECONDS"
    )
    mem_knowledge_write_timeout_seconds: float = Field(
        default=600.0, gt=0, validation_alias="MEM_KNOWLEDGE_WRITE_TIMEOUT_SECONDS"
    )
    mem_knowledge_stream_read_timeout_seconds: float = Field(
        default=600.0, gt=0, validation_alias="MEM_KNOWLEDGE_STREAM_READ_TIMEOUT_SECONDS"
    )
    mem_knowledge_max_connections: int = Field(
        default=100, ge=1, validation_alias="MEM_KNOWLEDGE_MAX_CONNECTIONS"
    )
    mem_knowledge_max_keepalive_connections: int = Field(
        default=20, ge=0, validation_alias="MEM_KNOWLEDGE_MAX_KEEPALIVE_CONNECTIONS"
    )
    mem_knowledge_health_timeout_seconds: float = Field(
        default=3.0, gt=0, validation_alias="MEM_KNOWLEDGE_HEALTH_TIMEOUT_SECONDS"
    )
    # East-west retrieval protocol: http keeps /internal/v1/chunks/retrieval,
    # grpc uses KnowledgeRetrievalService with the same JSON body semantics.
    # Route forwarding, detached calls and readiness stay on the HTTP base URL.
    mem_knowledge_protocol: Literal["http", "grpc"] = Field(
        default="http", validation_alias="MEM_KNOWLEDGE_PROTOCOL"
    )
    mem_knowledge_grpc_target: str = Field(
        # One headless Service per workload (`clusterIP: None`) exposes both
        # 8080/http and 9090/grpc; round_robin then resolves per-Pod IPs under
        # the unchanged service name.
        default="dns:///mem-knowledge:9090",
        validation_alias="MEM_KNOWLEDGE_GRPC_TARGET",
    )
    mem_knowledge_grpc_timeout_seconds: float = Field(
        default=120.0,
        gt=0,
        validation_alias="MEM_KNOWLEDGE_GRPC_TIMEOUT_SECONDS",
    )
    # Deadline margin kept for the response trip and orchestration after the
    # knowledge call returns; must stay below the call budget.
    mem_knowledge_grpc_margin_seconds: float = Field(
        default=5.0,
        gt=0,
        validation_alias="MEM_KNOWLEDGE_GRPC_MARGIN_SECONDS",
    )
    model_service_connect_timeout_seconds: float = Field(
        default=5.0, gt=0, validation_alias="MODEL_SERVICE_CONNECT_TIMEOUT_SECONDS"
    )
    model_service_pool_timeout_seconds: float = Field(
        default=5.0, gt=0, validation_alias="MODEL_SERVICE_POOL_TIMEOUT_SECONDS"
    )
    model_service_read_timeout_seconds: float = Field(
        default=120.0, gt=0, validation_alias="MODEL_SERVICE_READ_TIMEOUT_SECONDS"
    )
    model_service_write_timeout_seconds: float = Field(
        default=60.0, gt=0, validation_alias="MODEL_SERVICE_WRITE_TIMEOUT_SECONDS"
    )
    model_service_max_connections: int = Field(
        default=100, ge=1, validation_alias="MODEL_SERVICE_MAX_CONNECTIONS"
    )
    model_service_max_keepalive_connections: int = Field(
        default=20, ge=0, validation_alias="MODEL_SERVICE_MAX_KEEPALIVE_CONNECTIONS"
    )
    # East-west dependency on the agent runtime adapter (dsh_agent chat and
    # builder plane). Unset or unreachable fails dsh endpoints closed at call
    # time; community deployments without dsh_agent are unaffected.
    agent_runtime_base_url: str = Field(
        default="http://127.0.0.1:8091",
        validation_alias="AGENT_RUNTIME_BASE_URL",
    )
    agent_runtime_connect_timeout_seconds: float = Field(
        default=5.0, gt=0, validation_alias="AGENT_RUNTIME_CONNECT_TIMEOUT_SECONDS"
    )
    agent_runtime_read_timeout_seconds: float = Field(
        default=120.0, gt=0, validation_alias="AGENT_RUNTIME_READ_TIMEOUT_SECONDS"
    )
    # SSE turns stream for the whole model generation; separate read budget.
    agent_runtime_chat_read_timeout_seconds: float = Field(
        default=600.0, gt=0, validation_alias="AGENT_RUNTIME_CHAT_READ_TIMEOUT_SECONDS"
    )
    # Upper bound for a single non-streamed builder call (test run, judge).
    agent_runtime_builder_read_timeout_seconds: float = Field(
        default=300.0, gt=0, validation_alias="AGENT_RUNTIME_BUILDER_READ_TIMEOUT_SECONDS"
    )
    model_service_invoke_connect_timeout_seconds: float = Field(
        default=5.0, gt=0, validation_alias="MODEL_SERVICE_INVOKE_CONNECT_TIMEOUT_SECONDS"
    )
    model_service_invoke_idle_timeout_seconds: float = Field(
        default=180.0, gt=0, validation_alias="MODEL_SERVICE_INVOKE_IDLE_TIMEOUT_SECONDS"
    )
    model_service_invoke_write_timeout_seconds: float = Field(
        default=60.0, gt=0, validation_alias="MODEL_SERVICE_INVOKE_WRITE_TIMEOUT_SECONDS"
    )
    model_service_invoke_media_idle_timeout_seconds: float = Field(
        default=720.0, gt=0, validation_alias="MODEL_SERVICE_INVOKE_MEDIA_IDLE_TIMEOUT_SECONDS"
    )
    # Wall-clock cap for one invoke stream. A continuously producing stream
    # never trips the idle timeout, so entries without an inbound deadline
    # (HTTP chat, drafts) need this explicit total.
    model_service_invoke_stream_budget_seconds: float = Field(
        default=3600.0, gt=0, validation_alias="MODEL_SERVICE_INVOKE_STREAM_BUDGET_SECONDS"
    )
    # East-west runtime invoke protocol: http keeps the SSE frame contract,
    # grpc uses ModelInvokeService with the same frame semantics.
    app_model_protocol: Literal["http", "grpc"] = Field(
        default="http", validation_alias="APP_MODEL_PROTOCOL"
    )
    model_service_grpc_target: str = Field(
        # One headless Service per workload (`clusterIP: None`) exposes both
        # 8080/http and 9090/grpc; round_robin then resolves per-Pod IPs under
        # the unchanged service name.
        default="dns:///model-service:9090",
        validation_alias="MODEL_SERVICE_GRPC_TARGET",
    )
    model_service_invoke_call_budget_seconds: float = Field(
        default=180.0,
        gt=0,
        validation_alias="MODEL_SERVICE_INVOKE_CALL_BUDGET_SECONDS",
    )
    model_service_invoke_media_call_budget_seconds: float = Field(
        default=720.0,
        gt=0,
        validation_alias="MODEL_SERVICE_INVOKE_MEDIA_CALL_BUDGET_SECONDS",
    )
    # Deadline margin kept for the response trip and orchestration after the
    # model call returns; must stay below both call budgets.
    model_service_invoke_grpc_margin_seconds: float = Field(
        default=30.0,
        gt=0,
        validation_alias="MODEL_SERVICE_INVOKE_GRPC_MARGIN_SECONDS",
    )
    # Model-channel credential master key (host `settings.MODEL_CREDENTIALS_KEY`);
    # base64 32-byte key backing the envelope cipher for channel secrets. An
    # empty value fails the cipher closed the moment a credential is built
    # (same behavior as the monolith).
    model_credentials_key: SecretStr = Field(
        default=SecretStr(""), validation_alias="MODEL_CREDENTIALS_KEY"
    )
    # Least-used channel routing knobs (host `settings.MODEL_USAGE_*`); same env
    # names and defaults.
    model_usage_least_used_enabled: bool = Field(
        default=True, validation_alias="MODEL_USAGE_LEAST_USED_ENABLED"
    )
    model_usage_load_window_minutes: int = Field(
        default=15, ge=1, validation_alias="MODEL_USAGE_LOAD_WINDOW_MINUTES"
    )
    # Channel-resolution mode (host `settings.MODEL_CHANNEL_RESOLUTION`): a
    # migration-window switch consumed by the model config service.
    model_channel_resolution: str = Field(
        default="prefer", validation_alias="MODEL_CHANNEL_RESOLUTION"
    )
    # Agent history window (host `settings.AGENT_MAX_HISTORY`); same env name
    # and default.
    agent_max_history: int = Field(
        default=20, ge=1, validation_alias="AGENT_MAX_HISTORY"
    )
    # Multi-agent streaming concurrency gate (per process). Requests beyond the
    # limit queue without holding a DB connection; 0 disables the limit. A
    # streaming turn holds one connection for the shared session and opens
    # another one, so keep the limit below a quarter of (pool + overflow).
    multi_agent_stream_max_concurrency: int = Field(
        default=16, ge=0, validation_alias="MULTI_AGENT_STREAM_MAX_CONCURRENCY"
    )
    # Queue wait budget in seconds; on timeout the stream emits an error event.
    # 0 means wait indefinitely.
    multi_agent_stream_queue_timeout: float = Field(
        default=120.0, ge=0, validation_alias="MULTI_AGENT_STREAM_QUEUE_TIMEOUT"
    )
    # In-process batch persistence queue tuning (host `settings.BATCH_PERSIST_*`);
    # same env names and defaults.
    batch_persist_queue_size: int = Field(
        default=10000, ge=1, validation_alias="BATCH_PERSIST_QUEUE_SIZE"
    )
    batch_persist_max_batch: int = Field(
        default=50, ge=1, validation_alias="BATCH_PERSIST_MAX_BATCH"
    )
    batch_persist_max_wait_ms: int = Field(
        default=500, ge=0, validation_alias="BATCH_PERSIST_MAX_WAIT_MS"
    )
    batch_persist_put_timeout_ms: int = Field(
        default=100, ge=0, validation_alias="BATCH_PERSIST_PUT_TIMEOUT_MS"
    )
    workflow_node_execution_retention_enabled: bool = Field(
        default=True, validation_alias="WORKFLOW_NODE_EXECUTION_RETENTION_ENABLED"
    )
    # Use the monolith's BERT_URL; keep the former service-specific URL as an
    # alias for existing deployments. An empty URL/API key/model disables detection.
    fast_write_emotion_url: str = Field(
        default="", validation_alias=AliasChoices("BERT_URL", "FAST_WRITE_EMOTION_URL")
    )
    fast_write_emotion_model: str = Field(
        default="", validation_alias="FAST_WRITE_EMOTION_MODEL"
    )
    fast_write_emotion_api_key: SecretStr = Field(
        default=SecretStr(""), validation_alias="FAST_WRITE_EMOTION_API_KEY"
    )
    fast_write_emotion_http_timeout_seconds: float = Field(
        default=2.0, gt=0, validation_alias="FAST_WRITE_EMOTION_HTTP_TIMEOUT_SECONDS"
    )
    llm_network_retry_attempts: int = Field(
        default=3, ge=1, validation_alias="LLM_NETWORK_RETRY_ATTEMPTS"
    )
    knowledge_retrieval_graph_max_concurrency: int = Field(
        default=2, ge=1, validation_alias="KNOWLEDGE_RETRIEVAL_GRAPH_MAX_CONCURRENCY"
    )
    knowledge_graph_extract_max_concurrency: int = Field(
        default=4, ge=1, le=16, validation_alias="KNOWLEDGE_GRAPH_EXTRACT_MAX_CONCURRENCY"
    )
    knowledge_graph_retrieval_timeout_ms: int = Field(
        default=15000, ge=1000, le=30000, validation_alias="KNOWLEDGE_GRAPH_RETRIEVAL_TIMEOUT_MS"
    )

    # Object storage backend (host parity): local filesystem, MinIO, Aliyun OSS
    # or S3. Files land in the deployment's existing storage so the monolith
    # and this service read the same objects during the coexistence period.
    # Share tokens are signed with the deployment SECRET_KEY, so there is no
    # default: a public fallback would make them forgeable.
    secret_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias="SECRET_KEY",
    )
    # A non-default absolute value is the local storage root (share it between
    # services); the default keeps the legacy cwd-relative storage/files root.
    file_path: str = Field(default="/files", validation_alias="FILE_PATH")
    storage_type: str = Field(default="local", validation_alias="STORAGE_TYPE")
    minio_endpoint_url: str = Field(default="", validation_alias="MINIO_ENDPOINT_URL")
    minio_access_key_id: str = Field(default="", validation_alias="MINIO_ACCESS_KEY_ID")
    minio_secret_access_key: SecretStr = Field(
        default=SecretStr(""), validation_alias="MINIO_SECRET_ACCESS_KEY"
    )
    minio_bucket_name: str = Field(default="", validation_alias="MINIO_BUCKET_NAME")
    minio_region: str = Field(default="", validation_alias="MINIO_REGION")
    oss_endpoint: str = Field(default="", validation_alias="OSS_ENDPOINT")
    oss_access_key_id: str = Field(default="", validation_alias="OSS_ACCESS_KEY_ID")
    oss_access_key_secret: SecretStr = Field(
        default=SecretStr(""), validation_alias="OSS_ACCESS_KEY_SECRET"
    )
    oss_bucket_name: str = Field(default="", validation_alias="OSS_BUCKET_NAME")
    s3_region: str = Field(default="", validation_alias="S3_REGION")
    s3_access_key_id: str = Field(default="", validation_alias="S3_ACCESS_KEY_ID")
    s3_secret_access_key: SecretStr = Field(
        default=SecretStr(""), validation_alias="S3_SECRET_ACCESS_KEY"
    )
    s3_bucket_name: str = Field(default="", validation_alias="S3_BUCKET_NAME")
    s3_endpoint_url: str = Field(default="", validation_alias="S3_ENDPOINT_URL")
    speedbear_base_url: str = Field(
        default="https://testspeedbear.redbearai.com",
        validation_alias="SPEEDBEAR_BASE_URL",
    )

    @classmethod
    def settings_customise_sources(
        cls,
        settings_cls: type[BaseSettings],
        init_settings: PydanticBaseSettingsSource,
        env_settings: PydanticBaseSettingsSource,
        dotenv_settings: PydanticBaseSettingsSource,
        file_secret_settings: PydanticBaseSettingsSource,
    ) -> tuple[PydanticBaseSettingsSource, ...]:
        """Use only the mapping already merged by bootstrap."""

        del cls, settings_cls, env_settings, dotenv_settings, file_secret_settings
        return (init_settings,)

    @field_validator("secret_key")
    @classmethod
    def validate_secret_key(cls, value: SecretStr) -> SecretStr:
        return _validate_secret_key(value)

    @field_validator("application_service_log_level")
    @classmethod
    def normalize_log_level(cls, value: str) -> str:
        normalized = value.upper()
        if normalized not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("APPLICATION_SERVICE_LOG_LEVEL is invalid")
        return normalized

    @model_validator(mode="after")
    def check_usage_stream(self) -> AppServiceSettings:
        """Fail fast on an unusable usage stream key instead of writing to a wrong one."""

        stream = self.model_usage_stream_name
        if not stream:
            raise ValueError("MODEL_USAGE_STREAM resolved to an empty key")
        return self

    @model_validator(mode="after")
    def check_sse_timeout_ordering(self) -> AppServiceSettings:
        """Heartbeat must fire strictly before the idle close (and both stay
        below the gateway's 300s idle cutoff)."""

        if (
            self.application_service_sse_heartbeat_interval_seconds
            >= self.application_service_sse_idle_timeout_seconds
        ):
            raise ValueError(
                "APPLICATION_SERVICE_SSE_HEARTBEAT_INTERVAL_SECONDS must be smaller than "
                "APPLICATION_SERVICE_SSE_IDLE_TIMEOUT_SECONDS"
            )
        if self.application_service_sse_idle_timeout_seconds >= 300:
            raise ValueError(
                "APPLICATION_SERVICE_SSE_IDLE_TIMEOUT_SECONDS must stay below the "
                "gateway's 300s idle timeout"
            )
        return self

    @model_validator(mode="after")
    def check_grpc_invoke_settings(self) -> AppServiceSettings:
        """gRPC invoke needs a target and a margin that cannot starve the call."""

        if self.app_model_protocol != "grpc":
            return self
        if not self.model_service_grpc_target.strip():
            raise ValueError(
                "MODEL_SERVICE_GRPC_TARGET must be set when APP_MODEL_PROTOCOL=grpc"
            )
        margin = self.model_service_invoke_grpc_margin_seconds
        if margin >= self.model_service_invoke_call_budget_seconds:
            raise ValueError(
                "MODEL_SERVICE_INVOKE_GRPC_MARGIN_SECONDS must be smaller than "
                "MODEL_SERVICE_INVOKE_CALL_BUDGET_SECONDS"
            )
        if margin >= self.model_service_invoke_media_call_budget_seconds:
            raise ValueError(
                "MODEL_SERVICE_INVOKE_GRPC_MARGIN_SECONDS must be smaller than "
                "MODEL_SERVICE_INVOKE_MEDIA_CALL_BUDGET_SECONDS"
            )
        return self

    @model_validator(mode="after")
    def check_market_gateway_settings(self) -> AppServiceSettings:
        if self.application_service_market_mode != "gateway":
            return self
        if not self.market_service_base_url.strip():
            raise ValueError(
                "MARKET_SERVICE_BASE_URL must be set when "
                "APPLICATION_SERVICE_MARKET_MODE=gateway"
            )
        if not self.market_service_internal_token.get_secret_value().strip():
            raise ValueError(
                "MARKET_SERVICE_INTERNAL_TOKEN must be set when "
                "APPLICATION_SERVICE_MARKET_MODE=gateway"
            )
        return self

    @model_validator(mode="after")
    def check_knowledge_grpc_settings(self) -> AppServiceSettings:
        """gRPC retrieval needs a target and a margin that cannot starve the call."""

        if self.mem_knowledge_protocol != "grpc":
            return self
        if not self.mem_knowledge_grpc_target.strip():
            raise ValueError(
                "MEM_KNOWLEDGE_GRPC_TARGET must be set when MEM_KNOWLEDGE_PROTOCOL=grpc"
            )
        if (
            self.mem_knowledge_grpc_margin_seconds
            >= self.mem_knowledge_grpc_timeout_seconds
        ):
            raise ValueError(
                "MEM_KNOWLEDGE_GRPC_MARGIN_SECONDS must be smaller than "
                "MEM_KNOWLEDGE_GRPC_TIMEOUT_SECONDS"
            )
        return self

    @property
    def database_url_sync(self) -> str:
        return self._database_url("postgresql+psycopg")

    @property
    def database_url_async(self) -> str:
        return self._database_url("postgresql+asyncpg")

    def _database_url(self, scheme: str) -> str:
        user = quote_plus(self.db_user)
        password = quote_plus(self.db_password.get_secret_value())
        database = quote_plus(self.db_name)
        return f"{scheme}://{user}:{password}@{self.db_host}:{self.db_port}/{database}"

    def redis_url_for_db(self, database: int) -> str:
        password = self.redis_password.get_secret_value()
        auth = f":{quote_plus(password)}@" if password else ""
        return f"redis://{auth}{self.redis_host}:{self.redis_port}/{database}"

    @property
    def redis_url(self) -> str:
        return self.redis_url_for_db(self.redis_db)

    @property
    def celery_broker(self) -> str:
        return self.celery_broker_url.strip() or self.redis_url_for_db(
            self.celery_broker_db
        )

    @property
    def celery_result_backend_url(self) -> str:
        return self.celery_result_backend.strip() or self.redis_url_for_db(
            self.celery_result_db
        )

    def _deployment_scoped_name(self, explicit: str, base: str, env_name: str) -> str:
        """Resolve a deployment-scoped Redis name from an override or DB_NAME."""

        explicit = explicit.strip()
        if explicit:
            if any(ch.isspace() for ch in explicit):
                raise ValueError(f"{env_name} must not contain whitespace")
            return explicit
        db_name = self.db_name.strip()
        if not db_name or any(ch.isspace() for ch in db_name):
            raise ValueError(
                f"DB_NAME must be non-empty without whitespace to derive {env_name}"
            )
        return f"{base}:{db_name}"

    @property
    def model_usage_stream_name(self) -> str:
        """Resolve the deployment-scoped usage stream key."""

        explicit = self.model_usage_stream.strip()
        if explicit:
            if any(ch.isspace() for ch in explicit):
                raise ValueError("MODEL_USAGE_STREAM must not contain whitespace")
            return explicit
        db_name = self.db_name.strip()
        if not db_name or any(ch.isspace() for ch in db_name):
            raise ValueError(
                "DB_NAME must be non-empty without whitespace to derive MODEL_USAGE_STREAM"
            )
        return f"model:usage:{db_name}"

    @property
    def acl_rules_key_name(self) -> str:
        """Resolve the deployment-scoped ACL rule blob key."""

        return self._deployment_scoped_name(self.acl_rules_key, "acl:rules", "ACL_RULES_KEY")

    @property
    def acl_rules_changed_channel_name(self) -> str:
        """Resolve the deployment-scoped ACL change pub/sub channel."""

        return self._deployment_scoped_name(
            self.acl_rules_changed_channel,
            "acl:rules:changed",
            "ACL_RULES_CHANGED_CHANNEL",
        )

    def safe_summary(self) -> dict[str, Any]:
        """Return only non-sensitive startup metadata."""

        return {
            "service": self.service_name,
            "deployment_mode": self.deployment_mode,
            "host": self.application_service_host,
            "port": self.application_service_port,
            "auth_mode": self.application_service_auth_mode,
            "db_host": self.db_host,
            "db_port": self.db_port,
            "redis_host": self.redis_host,
            "redis_port": self.redis_port,
            "db_pool_size": self.application_service_db_pool_size,
        }


_configured_settings: AppServiceSettings | None = None


def configure_settings(settings: AppServiceSettings) -> None:
    """Record the process-level settings at assembly time.

    The monolith relies on the module-level `app.core.config.settings` singleton;
    services inject settings explicitly at assembly so `create_app(settings)`
    keeps test injection and runtime reads consistent.
    """

    global _configured_settings
    _configured_settings = settings


def current_settings() -> AppServiceSettings:
    """Return the effective settings; falls back to env construction when the
    app has not been assembled (script / bare unit-test scenarios)."""

    if _configured_settings is not None:
        return _configured_settings
    from .bootstrap import get_settings

    return get_settings()
