"""Validated configuration contracts for the knowledge service."""

from __future__ import annotations

from decimal import Decimal
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote_plus, urlparse
from uuid import UUID

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict

from .worker_defaults import WORKER_HEALTH_STATE_FILE

DEFAULT_FAQ_IMPORT_PENDING_TIMEOUT_SECONDS = 30 * 60


class KnowledgeSettings(BaseSettings):
    """Immutable settings constructed only from the bootstrap merge."""

    model_config = SettingsConfigDict(
        case_sensitive=False,
        extra="ignore",
        frozen=True,
        populate_by_name=True,
    )

    service_name: Literal["mem-knowledge"] = "mem-knowledge"
    kb_langfuse_enabled: bool = Field(default=False, validation_alias="KB_LANGFUSE_ENABLED")
    # 可选观测配置无效时关闭内容采集，不能影响业务进程启动。
    kb_langfuse_io_mode: str = Field(default="summary", validation_alias="KB_LANGFUSE_IO_MODE")
    kb_langfuse_preview_kb_id: str = Field(
        default="", validation_alias="KB_LANGFUSE_PREVIEW_KB_ID"
    )
    kb_langfuse_environment: str = Field(
        default="", validation_alias="LANGFUSE_TRACING_ENVIRONMENT"
    )
    langfuse_host: str = Field(default="", validation_alias="LANGFUSE_HOST")
    langfuse_public_key: SecretStr | None = Field(
        default=None, validation_alias="LANGFUSE_PUBLIC_KEY",
    )
    langfuse_secret_key: SecretStr | None = Field(
        default=None, validation_alias="LANGFUSE_SECRET_KEY",
    )
    # 仅 API 进程需要回查权限。未单独配置时沿用原项目密钥。
    langfuse_read_public_key: SecretStr | None = Field(
        default=None, validation_alias="LANGFUSE_READ_PUBLIC_KEY",
    )
    langfuse_read_secret_key: SecretStr | None = Field(
        default=None, validation_alias="LANGFUSE_READ_SECRET_KEY",
    )

    kb_knowledge_folder_max_depth: int = Field(
        default=3, ge=1, validation_alias="KB_KNOWLEDGE_FOLDER_MAX_DEPTH",
    )
    kb_file_folder_max_depth: int = Field(
        default=4, ge=1, validation_alias="KB_FILE_FOLDER_MAX_DEPTH",
    )

    kb_wiki_batch_kbs: frozenset[UUID | Literal["*"]] = Field(
        default_factory=frozenset, validation_alias="KB_WIKI_BATCH_KBS",
    )
    kb_wiki_batch_size: int = Field(default=8, ge=1, le=32, validation_alias="KB_WIKI_BATCH_SIZE")
    kb_wiki_batch_max_chunks: int = Field(
        default=4096, ge=1, validation_alias="KB_WIKI_BATCH_MAX_CHUNKS"
    )
    kb_wiki_batch_max_workers_per_kb: int = Field(
        default=2, ge=1, le=32, validation_alias="KB_WIKI_BATCH_MAX_WORKERS_PER_KB",
    )
    kb_wiki_recovery_enabled: bool = Field(
        default=True, validation_alias="KB_WIKI_RECOVERY_ENABLED"
    )
    kb_wiki_recovery_mode: Literal["off", "observe", "active"] = Field(
        default="observe", validation_alias="KB_WIKI_RECOVERY_MODE"
    )
    kb_wiki_recovery_kbs: frozenset[UUID | Literal["*"]] = Field(
        default=frozenset({"*"}), validation_alias="KB_WIKI_RECOVERY_KBS",
    )
    kb_wiki_map_soft_seconds: int = Field(
        default=2400, ge=1, validation_alias="KB_WIKI_MAP_SOFT_SECONDS"
    )
    kb_wiki_map_hard_seconds: int = Field(
        default=3000, ge=2, validation_alias="KB_WIKI_MAP_HARD_SECONDS"
    )
    kb_wiki_map_ack_seconds: int = Field(
        default=3600, ge=3, validation_alias="KB_WIKI_MAP_ACK_SECONDS"
    )

    @property
    def wiki_map_hard_limit(self) -> int:
        return min(self.kb_task_time_limit_seconds, self.kb_wiki_map_hard_seconds)

    @property
    def wiki_map_soft_limit(self) -> int:
        return min(
            self.kb_task_soft_time_limit_seconds, self.kb_wiki_map_soft_seconds,
            self.wiki_map_hard_limit - 1,
        )

    @property
    def wiki_scan_kbs(self) -> frozenset[UUID | Literal["*"]]:
        if not self.kb_wiki_recovery_enabled or self.kb_wiki_recovery_mode == "off":
            return frozenset()
        batch, selected = self.kb_wiki_batch_kbs, self.kb_wiki_recovery_kbs
        if "*" in batch:
            return selected
        return batch if "*" in selected else batch & selected

    def wiki_recovery_enabled(self, kb_id: UUID | str) -> bool:
        selected = self.wiki_scan_kbs
        return self.kb_wiki_recovery_mode == "active" and (
            "*" in selected or UUID(str(kb_id)) in selected
        )

    kb_wiki_cas_retries: int = Field(default=1, ge=0, le=8, validation_alias="KB_WIKI_CAS_RETRIES")
    kb_wiki_page_seconds: int = Field(default=300, ge=1, validation_alias="KB_WIKI_PAGE_SECONDS")
    kb_wiki_compact_calls: int = Field(default=12, ge=0, validation_alias="KB_WIKI_COMPACT_CALLS")

    @field_validator("kb_wiki_batch_kbs", "kb_wiki_recovery_kbs", mode="before")
    @classmethod
    def _parse_batch_kbs(cls, value):
        if isinstance(value, str):
            return [v.strip() for v in value.split(",") if v.strip()]
        return value

    def wiki_batch_enabled(self, kb_id: UUID | str) -> bool:
        return "*" in self.kb_wiki_batch_kbs or UUID(str(kb_id)) in self.kb_wiki_batch_kbs

    # Wiki execution budgets are ceilings, not content truncation policies.
    kb_wiki_segment_tokens: int = Field(default=32768, ge=128,
                                       validation_alias="KB_WIKI_SEGMENT_TOKENS")
    kb_wiki_input_tokens: int = Field(default=65536, ge=512,
                                     validation_alias="KB_WIKI_INPUT_TOKENS")
    kb_wiki_output_tokens: int = Field(default=32768, ge=256,
                                      validation_alias="KB_WIKI_OUTPUT_TOKENS")
    kb_wiki_max_segments: int = Field(default=256, ge=1,
                                     validation_alias="KB_WIKI_MAX_SEGMENTS")
    # Zero permits the complete candidate set; positive limits fail instead of truncating.
    kb_wiki_max_topics: int = Field(default=0, ge=0, validation_alias="KB_WIKI_MAX_TOPICS")
    kb_wiki_parallelism: int = Field(default=4, ge=1, le=16,
                                     validation_alias="KB_WIKI_PARALLELISM")
    kb_wiki_continuations: int = Field(default=3, ge=0, le=8,
                                      validation_alias="KB_WIKI_CONTINUATIONS")
    kb_wiki_repair_attempts: int = Field(default=2, ge=0,
                                        validation_alias="KB_WIKI_REPAIR_ATTEMPTS")
    kb_wiki_failure_attempts: int = Field(default=3, ge=1,
                                         validation_alias="KB_WIKI_FAILURE_ATTEMPTS")
    kb_wiki_defer_attempts: int = Field(default=240, ge=1,
                                       validation_alias="KB_WIKI_DEFER_ATTEMPTS")
    kb_wiki_wait_timeout_seconds: int = Field(default=3600, ge=1,
                                             validation_alias="KB_WIKI_WAIT_TIMEOUT_SECONDS")
    kb_wiki_retry_delay_seconds: int = Field(default=15, ge=1,
                                            validation_alias="KB_WIKI_RETRY_DELAY_SECONDS")
    kb_wiki_compact_depth: int = Field(default=3, ge=1,
                                      validation_alias="KB_WIKI_COMPACT_DEPTH")
    kb_wiki_backfill_batch_size: int = Field(default=100, ge=1, le=1000,
                                            validation_alias="KB_WIKI_BACKFILL_BATCH_SIZE")
    kb_wiki_graph_node_limit: int = Field(default=500, ge=1,
                                         validation_alias="KB_WIKI_GRAPH_NODE_LIMIT")
    kb_wiki_graph_edge_limit: int = Field(default=2000, ge=1,
                                         validation_alias="KB_WIKI_GRAPH_EDGE_LIMIT")

    # Shared environment variables
    deployment_mode: str = Field(default="community", validation_alias="DEPLOYMENT_MODE")
    db_host: str = Field(default="127.0.0.1", validation_alias="DB_HOST")
    db_port: int = Field(default=5432, ge=1, le=65535, validation_alias="DB_PORT")
    db_user: str = Field(default="postgres", validation_alias="DB_USER")
    db_password: SecretStr = Field(default=SecretStr("password"), validation_alias="DB_PASSWORD")
    db_name: str = Field(default="redbear-mem", validation_alias="DB_NAME")
    db_auto_upgrade: bool = Field(default=False, validation_alias="DB_AUTO_UPGRADE")
    redis_host: str = Field(default="127.0.0.1", validation_alias="REDIS_HOST")
    redis_port: int = Field(default=6379, ge=1, le=65535, validation_alias="REDIS_PORT")
    redis_password: SecretStr = Field(default=SecretStr(""), validation_alias="REDIS_PASSWORD")
    redis_db: int = Field(default=1, ge=0, validation_alias="REDIS_DB")
    redis_db_celery_broker: int = Field(
        default=3,
        ge=0,
        validation_alias="REDIS_DB_CELERY_BROKER",
    )
    redis_db_celery_backend: int = Field(
        default=4,
        ge=0,
        validation_alias="REDIS_DB_CELERY_BACKEND",
    )
    celery_broker_url_value: SecretStr | None = Field(
        default=None,
        validation_alias="CELERY_BROKER_URL",
    )
    celery_result_backend_value: SecretStr | None = Field(
        default=None,
        validation_alias="CELERY_RESULT_BACKEND",
    )

    elasticsearch_host: str = Field(
        default="https://127.0.0.1",
        validation_alias="ELASTICSEARCH_HOST",
    )
    elasticsearch_port: int = Field(
        default=9200,
        ge=1,
        le=65535,
        validation_alias="ELASTICSEARCH_PORT",
    )
    elasticsearch_username: str = Field(
        default="elastic",
        validation_alias="ELASTICSEARCH_USERNAME",
    )
    elasticsearch_password: SecretStr = Field(
        default=SecretStr(""),
        validation_alias="ELASTICSEARCH_PASSWORD",
    )
    elasticsearch_verify_certs: bool = Field(
        default=False,
        validation_alias="ELASTICSEARCH_VERIFY_CERTS",
    )
    elasticsearch_ca_certs: str = Field(
        default="",
        validation_alias="ELASTICSEARCH_CA_CERTS",
    )
    elasticsearch_request_timeout: float = Field(
        default=100.0,
        gt=0,
        validation_alias="ELASTICSEARCH_REQUEST_TIMEOUT",
    )
    elasticsearch_retry_on_timeout: bool = Field(
        default=True,
        validation_alias="ELASTICSEARCH_RETRY_ON_TIMEOUT",
    )
    elasticsearch_max_retries: int = Field(
        default=10,
        ge=0,
        validation_alias="ELASTICSEARCH_MAX_RETRIES",
    )
    elasticsearch_vector_search_mode: Literal["script_score", "knn"] = Field(
        default="script_score", validation_alias="ELASTICSEARCH_VECTOR_SEARCH_MODE",
    )
    elasticsearch_knn_num_candidates: int | None = Field(
        default=None, ge=1, le=10_000, validation_alias="ELASTICSEARCH_KNN_NUM_CANDIDATES",
    )

    @field_validator("elasticsearch_vector_search_mode", mode="before")
    @classmethod
    def normalize_search_mode(cls, value: str) -> str:
        return value.strip().lower() or "script_score"

    @field_validator("elasticsearch_knn_num_candidates", mode="before")
    @classmethod
    def empty_candidates_as_default(cls, value: object) -> object:
        return None if isinstance(value, str) and not value.strip() else value

    storage_type: Literal["local", "oss", "s3", "minio"] = Field(
        default="local",
        validation_alias="STORAGE_TYPE",
    )
    storage_connection_pool_size: int = Field(
        default=16, ge=1, validation_alias="STORAGE_CONNECTION_POOL_SIZE",
    )
    storage_max_concurrency: int = Field(
        default=16, ge=1, validation_alias="STORAGE_MAX_CONCURRENCY",
    )
    kb_image_download_concurrency: int = Field(
        default=8, ge=1, validation_alias="KB_IMAGE_DOWNLOAD_CONCURRENCY",
    )
    file_path: Path = Field(default=Path("/files"), validation_alias="FILE_PATH")
    oss_endpoint: str = Field(default="", validation_alias="OSS_ENDPOINT")
    oss_access_key_id: SecretStr = Field(
        default=SecretStr(""),
        validation_alias="OSS_ACCESS_KEY_ID",
    )
    oss_access_key_secret: SecretStr = Field(
        default=SecretStr(""),
        validation_alias="OSS_ACCESS_KEY_SECRET",
    )
    oss_bucket_name: str = Field(default="", validation_alias="OSS_BUCKET_NAME")
    s3_region: str = Field(default="us-east-1", validation_alias="S3_REGION")
    s3_access_key_id: SecretStr = Field(
        default=SecretStr(""),
        validation_alias="S3_ACCESS_KEY_ID",
    )
    s3_secret_access_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias="S3_SECRET_ACCESS_KEY",
    )
    s3_bucket_name: str = Field(default="", validation_alias="S3_BUCKET_NAME")
    s3_endpoint_url: str = Field(default="", validation_alias="S3_ENDPOINT_URL")
    minio_endpoint_url: str = Field(default="", validation_alias="MINIO_ENDPOINT_URL")
    minio_access_key_id: SecretStr = Field(
        default=SecretStr(""),
        validation_alias="MINIO_ACCESS_KEY_ID",
    )
    minio_secret_access_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias="MINIO_SECRET_ACCESS_KEY",
    )
    minio_bucket_name: str = Field(default="", validation_alias="MINIO_BUCKET_NAME")
    minio_region: str = Field(default="us-east-1", validation_alias="MINIO_REGION")

    speedbear_base_url: str = Field(
        default="https://testspeedbear.redbearai.com",
        validation_alias="SPEEDBEAR_BASE_URL",
    )
    speedbear_auth_key: SecretStr = Field(
        default=SecretStr(""),
        validation_alias="SPEEDBEAR_AUTH_KEY",
    )

    # 模型服务 invoke 接缝（G4b 起凭据与选路全在 model-service；env 命名对齐宿主 core/api）
    model_service_base_url: str = Field(
        default="http://127.0.0.1:8080",
        validation_alias="MODEL_SERVICE_BASE_URL",
    )
    model_service_pool_timeout_seconds: float = Field(
        default=5.0,
        gt=0,
        validation_alias="MODEL_SERVICE_POOL_TIMEOUT_SECONDS",
    )
    # invoke IDLE 映射 httpx read，语义为**帧间隔**：LLM 档按服务侧 120s 首块档 + 余量
    model_service_invoke_connect_timeout_seconds: float = Field(
        default=5.0,
        gt=0,
        validation_alias="MODEL_SERVICE_INVOKE_CONNECT_TIMEOUT_SECONDS",
    )
    model_service_invoke_idle_timeout_seconds: float = Field(
        default=180.0,
        gt=0,
        validation_alias="MODEL_SERVICE_INVOKE_IDLE_TIMEOUT_SECONDS",
    )
    model_service_invoke_write_timeout_seconds: float = Field(
        default=60.0,
        gt=0,
        validation_alias="MODEL_SERVICE_INVOKE_WRITE_TIMEOUT_SECONDS",
    )
    # 媒体族（asr/image/video）档：IDLE 须大于服务侧媒体总档（≈660s = 600s 轮询上限 + 余量），
    # 否则 km 先断开而服务侧仍在轮询
    model_service_invoke_media_idle_timeout_seconds: float = Field(
        default=720.0,
        gt=0,
        validation_alias="MODEL_SERVICE_INVOKE_MEDIA_IDLE_TIMEOUT_SECONDS",
    )
    model_service_max_connections: int = Field(
        default=100,
        ge=1,
        validation_alias="MODEL_SERVICE_MAX_CONNECTIONS",
    )
    model_service_max_keepalive_connections: int = Field(
        default=20,
        ge=0,
        validation_alias="MODEL_SERVICE_MAX_KEEPALIVE_CONNECTIONS",
    )
    # East-west invoke protocol: http keeps the SSE/JSON invoke contract, grpc
    # uses ModelInvokeService with the same frame semantics. The management
    # availability probe (GET /internal/v1/models/{id}) stays HTTP.
    model_service_protocol: Literal["http", "grpc"] = Field(
        default="http", validation_alias="MODEL_SERVICE_PROTOCOL"
    )
    model_service_grpc_target: str = Field(
        default="dns:///model-service:9090",
        validation_alias="MODEL_SERVICE_GRPC_TARGET",
    )
    model_service_invoke_grpc_call_budget_seconds: float = Field(
        default=180.0,
        gt=0,
        validation_alias="MODEL_SERVICE_INVOKE_GRPC_CALL_BUDGET_SECONDS",
    )
    model_service_invoke_grpc_media_call_budget_seconds: float = Field(
        default=720.0,
        gt=0,
        validation_alias="MODEL_SERVICE_INVOKE_GRPC_MEDIA_CALL_BUDGET_SECONDS",
    )
    # Deadline margin kept for the response trip and orchestration after the
    # model call returns; must stay below both call budgets.
    model_service_invoke_grpc_margin_seconds: float = Field(
        default=5.0,
        gt=0,
        validation_alias="MODEL_SERVICE_INVOKE_GRPC_MARGIN_SECONDS",
    )

    llm_timeout: float = Field(default=120.0, gt=0, validation_alias="LLM_TIMEOUT")
    llm_max_retries: int = Field(default=2, ge=0, validation_alias="LLM_MAX_RETRIES")
    embedding_batch_size: int = Field(
        default=10,
        ge=1,
        validation_alias="EMBEDDING_BATCH_SIZE",
    )
    embedding_max_workers: int = Field(
        default=3,
        ge=1,
        validation_alias="EMBEDDING_MAX_WORKERS",
    )
    auto_questions_max_workers: int = Field(
        default=5,
        ge=1,
        validation_alias="AUTO_QUESTIONS_MAX_WORKERS",
    )
    knowledge_graph_extract_max_concurrency: int = Field(
        default=4,
        ge=1,
        le=16,
        validation_alias="KNOWLEDGE_GRAPH_EXTRACT_MAX_CONCURRENCY",
    )
    knowledge_graph_retrieval_timeout_ms: int = Field(
        default=15000,
        ge=1000,
        le=30000,
        validation_alias="KNOWLEDGE_GRAPH_RETRIEVAL_TIMEOUT_MS",
    )

    @field_validator("knowledge_graph_retrieval_timeout_ms", mode="before")
    @classmethod
    def _clamp_graph_retrieval_timeout(cls, value: Any) -> int:
        return max(1000, min(30000, int(value)))
    model_concurrency: int = Field(default=5, ge=1, validation_alias="MODEL_CONCURRENCY")
    model_http_max_connections: int = Field(
        default=300,
        ge=1,
        validation_alias="MODEL_HTTP_MAX_CONNECTIONS",
    )
    model_http_max_keepalive_connections: int = Field(
        default=50,
        ge=0,
        validation_alias="MODEL_HTTP_MAX_KEEPALIVE_CONNECTIONS",
    )
    model_http_trust_env: bool = Field(
        default=True,
        validation_alias="MODEL_HTTP_TRUST_ENV",
    )
    bedrock_max_pool_connections: int = Field(
        default=50,
        ge=1,
        validation_alias="BEDROCK_MAX_POOL_CONNECTIONS",
    )
    bedrock_max_retries: int = Field(
        default=2,
        ge=0,
        validation_alias="BEDROCK_MAX_RETRIES",
    )

    # Knowledge service environment variables
    kb_host: str = Field(default="0.0.0.0", validation_alias="KB_HOST")
    kb_port: int = Field(default=8080, ge=1, le=65535, validation_alias="KB_PORT")
    # gRPC retrieval listener (same process as FastAPI; uvicorn must run with
    # --loop asyncio because grpc.aio cannot run on uvloop). Port 0 binds an
    # ephemeral port in tests.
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
    kb_process_role: Literal[
        "api",
        "document_worker",
        "graphrag_worker",
        "qa_import_worker",
        "wiki_worker",
        "wiki_map_worker",
        "wiki_reduce_worker",
        "faq_worker",
        "chunk_indexer",
    ] = Field(default="api", validation_alias="KB_PROCESS_ROLE")
    kb_log_level: str = Field(default="INFO", validation_alias="KB_LOG_LEVEL")
    kb_log_format: str = Field(default="text", validation_alias="KB_LOG_FORMAT")
    kb_db_pool_size: int = Field(
        default=20,
        ge=1,
        validation_alias="KB_DB_POOL_SIZE",
    )
    kb_db_max_overflow: int = Field(
        default=10,
        ge=0,
        validation_alias="KB_DB_MAX_OVERFLOW",
    )
    kb_db_pool_recycle: int = Field(
        default=1800,
        ge=1,
        validation_alias="KB_DB_POOL_RECYCLE",
    )
    kb_db_pool_timeout: int = Field(
        default=30,
        ge=1,
        validation_alias="KB_DB_POOL_TIMEOUT",
    )
    kb_db_pool_pre_ping: bool = Field(
        default=True,
        validation_alias="KB_DB_POOL_PRE_PING",
    )
    kb_db_statement_timeout_ms: int = Field(
        default=60000,
        ge=1,
        validation_alias="KB_DB_STATEMENT_TIMEOUT_MS",
    )
    kb_redis_pool_size: int = Field(
        default=50,
        ge=1,
        validation_alias="KB_REDIS_POOL_SIZE",
    )
    kb_es_connections_per_node: int = Field(
        default=10,
        ge=1,
        validation_alias="KB_ES_CONNECTIONS_PER_NODE",
    )
    kb_vision_max_workers: int = Field(
        default=10,
        ge=1,
        validation_alias="KB_VISION_MAX_WORKERS",
    )
    max_document_pages: int = Field(
        default=200,
        ge=1,
        validation_alias="MAX_DOCUMENT_PAGES",
    )
    mineru_v3_apiserver: str = Field(
        default="http://127.0.0.1:18000",
        validation_alias="MINERU_V3_APISERVER",
    )
    mineru_v3_request_timeout_seconds: float = Field(
        default=600.0,
        gt=0,
        validation_alias="MINERU_V3_REQUEST_TIMEOUT_SECONDS",
    )
    mineru_v3_poll_interval_seconds: float = Field(
        default=2.0,
        gt=0,
        validation_alias="MINERU_V3_POLL_INTERVAL_SECONDS",
    )
    mineru_v3_poll_timeout_seconds: float = Field(
        default=1800.0,
        gt=0,
        validation_alias="MINERU_V3_POLL_TIMEOUT_SECONDS",
    )
    textln_apiserver: str = Field(
        default="https://api.textin.com/ai/service/v1/pdf_to_markdown",
        validation_alias="TEXTLN_APISERVER",
    )
    textln_app_id: SecretStr = Field(
        default=SecretStr(""),
        validation_alias="TEXTLN_APP_ID",
    )
    textln_secret_code: SecretStr = Field(
        default=SecretStr(""),
        validation_alias="TEXTLN_SECRET_CODE",
    )
    textln_request_timeout_seconds: float = Field(
        default=600.0,
        gt=0,
        validation_alias="TEXTLN_REQUEST_TIMEOUT_SECONDS",
    )
    tika_server_jar: str = Field(
        default="file:///opt/tika/tika-server-standard-3.1.0.jar",
        validation_alias="TIKA_SERVER_JAR",
    )
    libreoffice_path: Path = Field(
        default=Path("/usr/bin/soffice"),
        validation_alias="LIBREOFFICE_PATH",
    )
    libreoffice_timeout_seconds: float = Field(
        default=120.0,
        gt=0,
        validation_alias="LIBREOFFICE_TIMEOUT_SECONDS",
    )
    file_local_server_url: str = Field(
        default="",
        validation_alias="FILE_LOCAL_SERVER_URL",
    )
    kb_health_probe_timeout_seconds: float = Field(
        default=3.0,
        gt=0,
        validation_alias="KB_HEALTH_PROBE_TIMEOUT_SECONDS",
    )
    kb_worker_health_state_file: Path = Field(
        default=WORKER_HEALTH_STATE_FILE,
        validation_alias="KB_WORKER_HEALTH_STATE_FILE",
    )
    kb_worker_prefetch_multiplier: int = Field(
        default=1,
        ge=1,
        validation_alias="KB_WORKER_PREFETCH_MULTIPLIER",
    )
    kb_task_heartbeat_seconds: float = Field(
        default=30.0,
        ge=10.0,
        validation_alias="KB_TASK_HEARTBEAT_SECONDS",
    )
    kb_progress_flush_interval_seconds: float = Field(
        default=3.0,
        ge=1.0,
        validation_alias="KB_PROGRESS_FLUSH_INTERVAL_SECONDS",
    )
    kb_task_time_limit_seconds: int = Field(
        default=3600,
        ge=1,
        validation_alias="KB_TASK_TIME_LIMIT_SECONDS",
    )
    kb_faq_import_pending_timeout_seconds: int = Field(
        default=DEFAULT_FAQ_IMPORT_PENDING_TIMEOUT_SECONDS,
        ge=1,
        validation_alias="KB_FAQ_IMPORT_PENDING_TIMEOUT_SECONDS",
    )
    kb_task_soft_time_limit_seconds: int = Field(
        default=3000,
        ge=1,
        validation_alias="KB_TASK_SOFT_TIME_LIMIT_SECONDS",
    )
    kb_result_expires_seconds: int = Field(
        default=3600,
        ge=1,
        validation_alias="KB_RESULT_EXPIRES_SECONDS",
    )
    # Auth gateway cut-over (评审稿 4.3)：direct 社区默认（独立部署无需企业包）；
    # gateway（企业版双通道）需私有 enterprise-extensions 包，缺失即启动期报错——
    # 企业部署须显式设 KB_AUTH_MODE=gateway（外层仓库 k8s 已显式声明，不依赖默认值）
    kb_auth_mode: Literal["direct", "gateway"] = Field(
        default="direct",
        validation_alias="KB_AUTH_MODE",
    )
    kb_service_name: str = Field(default="kb", validation_alias="KB_SERVICE_NAME")
    kb_jwks_url: str | None = Field(default=None, validation_alias="KB_JWKS_URL")
    kb_kill_switch_file: str | None = Field(
        default=None,
        validation_alias="KB_KILL_SWITCH_FILE",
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

    # Knowledge business environment variables
    knowledge_capacity_quota_gb: Decimal | None = Field(
        default=None,
        ge=0,
        allow_inf_nan=False,
        validation_alias="QUOTA_KNOWLEDGE_CAPACITY_QUOTA",
    )

    @field_validator("knowledge_capacity_quota_gb", mode="before")
    @classmethod
    def _empty_knowledge_capacity_quota(cls, value: Any) -> Any:
        if isinstance(value, str) and not value.strip():
            return None
        return value

    max_file_size: int = Field(
        default=52428800,
        ge=1,
        validation_alias="MAX_FILE_SIZE",
    )
    kb_chunk_pg_write_batch_size: int = Field(
        default=100, ge=1, validation_alias="KB_CHUNK_PG_WRITE_BATCH_SIZE"
    )
    kb_chunk_es_fetch_size: int = Field(
        default=10, ge=1, validation_alias="KB_CHUNK_ES_FETCH_SIZE"
    )
    kb_chunk_es_scan_interval_seconds: float = Field(
        default=1, gt=0, validation_alias="KB_CHUNK_ES_SCAN_INTERVAL_SECONDS"
    )
    kb_chunk_es_lease_seconds: int = Field(
        default=120, ge=2, validation_alias="KB_CHUNK_ES_LEASE_SECONDS"
    )
    kb_chunk_es_lease_renew_interval_seconds: float = Field(
        default=30, gt=0, validation_alias="KB_CHUNK_ES_LEASE_RENEW_INTERVAL_SECONDS"
    )
    kb_chunk_es_max_attempts: int = Field(
        default=3, ge=1, validation_alias="KB_CHUNK_ES_MAX_ATTEMPTS"
    )
    kb_chunk_legacy_wait_seconds: float = Field(
        default=30, gt=0, validation_alias="KB_CHUNK_LEGACY_WAIT_SECONDS"
    )
    kb_chunk_read_from_es: bool = Field(default=False, validation_alias="KB_CHUNK_READ_FROM_ES")

    max_chunk_batch_size: int = Field(
        default=8,
        ge=1,
        validation_alias="MAX_CHUNK_BATCH_SIZE",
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

    @field_validator("kb_log_level")
    @classmethod
    def normalize_log_level(cls, value: str) -> str:
        normalized = value.upper()
        if normalized not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("KB_LOG_LEVEL is invalid")
        return normalized

    @model_validator(mode="after")
    def validate_storage(self) -> KnowledgeSettings:
        if self.storage_type == "local" and not self.file_path.is_absolute():
            raise ValueError("FILE_PATH must be absolute for local storage")
        required: dict[str, tuple[tuple[str, str | SecretStr], ...]] = {
            "oss": (
                ("OSS_ENDPOINT", self.oss_endpoint),
                ("OSS_ACCESS_KEY_ID", self.oss_access_key_id),
                ("OSS_ACCESS_KEY_SECRET", self.oss_access_key_secret),
                ("OSS_BUCKET_NAME", self.oss_bucket_name),
            ),
            "s3": (
                ("S3_REGION", self.s3_region),
                ("S3_ACCESS_KEY_ID", self.s3_access_key_id),
                ("S3_SECRET_ACCESS_KEY", self.s3_secret_access_key),
                ("S3_BUCKET_NAME", self.s3_bucket_name),
            ),
            "minio": (
                ("MINIO_ENDPOINT_URL", self.minio_endpoint_url),
                ("MINIO_ACCESS_KEY_ID", self.minio_access_key_id),
                ("MINIO_SECRET_ACCESS_KEY", self.minio_secret_access_key),
                ("MINIO_BUCKET_NAME", self.minio_bucket_name),
            ),
        }
        for field_name, value in required.get(self.storage_type, ()):
            raw_value = value.get_secret_value() if isinstance(value, SecretStr) else value
            if not raw_value:
                raise ValueError(f"{field_name} is required for {self.storage_type} storage")
        if self.kb_task_soft_time_limit_seconds >= self.kb_task_time_limit_seconds:
            raise ValueError(
                "KB_TASK_SOFT_TIME_LIMIT_SECONDS must be less than "
                "KB_TASK_TIME_LIMIT_SECONDS"
            )
        if self.wiki_map_hard_limit >= self.kb_wiki_map_ack_seconds:
            raise ValueError("Wiki Map hard limit must be below its broker ACK timeout")
        if not self.kb_worker_health_state_file.is_absolute():
            raise ValueError("KB_WORKER_HEALTH_STATE_FILE must be absolute")
        return self

    @model_validator(mode="after")
    def validate_model_service_grpc(self) -> KnowledgeSettings:
        """gRPC invoke needs a target and a margin that cannot starve the call."""

        if self.model_service_protocol != "grpc":
            return self
        if not self.model_service_grpc_target.strip():
            raise ValueError(
                "MODEL_SERVICE_GRPC_TARGET must be set when "
                "MODEL_SERVICE_PROTOCOL=grpc"
            )
        margin = self.model_service_invoke_grpc_margin_seconds
        if margin >= self.model_service_invoke_grpc_call_budget_seconds:
            raise ValueError(
                "MODEL_SERVICE_INVOKE_GRPC_MARGIN_SECONDS must be smaller than "
                "MODEL_SERVICE_INVOKE_GRPC_CALL_BUDGET_SECONDS"
            )
        if margin >= self.model_service_invoke_grpc_media_call_budget_seconds:
            raise ValueError(
                "MODEL_SERVICE_INVOKE_GRPC_MARGIN_SECONDS must be smaller than "
                "MODEL_SERVICE_INVOKE_GRPC_MEDIA_CALL_BUDGET_SECONDS"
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

    @property
    def celery_broker_url(self) -> str:
        if self.celery_broker_url_value:
            value = self.celery_broker_url_value.get_secret_value()
            if value:
                return value
        return self.redis_url_for_db(self.redis_db_celery_broker)

    @property
    def celery_result_backend(self) -> str:
        if self.celery_result_backend_value:
            value = self.celery_result_backend_value.get_secret_value()
            if value:
                return value
        return self.redis_url_for_db(self.redis_db_celery_backend)

    @property
    def elasticsearch_hosts(self) -> list[str]:
        parsed = urlparse(self.elasticsearch_host)
        if parsed.scheme:
            host = parsed.hostname or self.elasticsearch_host
            scheme = parsed.scheme
        else:
            host = self.elasticsearch_host
            scheme = "https"
        return [f"{scheme}://{host}:{self.elasticsearch_port}"]

    def safe_summary(self) -> dict[str, Any]:
        """Return only non-sensitive startup metadata."""

        return {
            "service": self.service_name,
            "deployment_mode": self.deployment_mode,
            "process_role": self.kb_process_role,
            "chunk_read_source": "es" if self.kb_chunk_read_from_es else "pg",
            "host": self.kb_host,
            "port": self.kb_port,
            "grpc_server_enabled": self.grpc_server_enabled,
            "grpc_port": self.grpc_port,
            "model_service_protocol": self.model_service_protocol,
            "db_host": self.db_host,
            "db_port": self.db_port,
            "redis_host": self.redis_host,
            "redis_port": self.redis_port,
            "elasticsearch_hosts": self.elasticsearch_hosts,
            "storage_type": self.storage_type,
            "db_pool_size": self.kb_db_pool_size,
            "db_auto_upgrade": self.db_auto_upgrade,
            "max_document_pages": self.max_document_pages,
            "task_heartbeat_seconds": self.kb_task_heartbeat_seconds,
            "progress_flush_interval_seconds": self.kb_progress_flush_interval_seconds,
        }
