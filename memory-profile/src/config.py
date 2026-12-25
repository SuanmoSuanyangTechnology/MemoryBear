"""Immutable configuration for the profile API process."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Literal
from urllib.parse import quote_plus, urlparse

from pydantic import (
    AliasChoices,
    ConfigDict,
    Field,
    SecretStr,
    field_validator,
    model_validator,
)
from pydantic_settings import BaseSettings
from sqlalchemy.engine import make_url


def _redis_url_with_db(url: str, db: int) -> str:
    """Return ``url`` pointed at logical Redis database ``db``."""

    return urlparse(url)._replace(path=f"/{db}").geturl()


def _as_asyncpg_url(value: str) -> str:
    url = make_url(value)
    if url.get_backend_name() not in {"postgres", "postgresql"}:
        raise ValueError("PostgreSQL URL required")
    return url.set(drivername="postgresql+asyncpg").render_as_string(hide_password=False)


class ProfileSettings(BaseSettings):
    model_config = ConfigDict(frozen=True, extra="ignore", case_sensitive=False)

    dashboard_implicit_emotions_target: Literal["api", "paused", "jobs"] = Field(
        "jobs", validation_alias="DASHBOARD_IMPLICIT_EMOTIONS_TARGET"
    )
    metadata_migration_enabled: bool = Field(
        False, validation_alias="JOBS_METADATA_MIGRATION_ENABLED"
    )
    #: Wall-clock budget of one in-merge metadata migration (API parity).
    metadata_migration_timeout_seconds: int = Field(
        60, ge=1, validation_alias="METADATA_MIGRATION_TIMEOUT_SECONDS"
    )

    deployment_mode: str = Field("community", validation_alias="DEPLOYMENT_MODE")
    service_name: str = Field("memory-profile", validation_alias="PROFILE_SERVICE_NAME")
    host: str = Field("0.0.0.0", validation_alias="PROFILE_HOST")
    port: int = Field(8080, validation_alias="PROFILE_PORT")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(
        "INFO", validation_alias="PROFILE_LOG_LEVEL"
    )
    log_format: Literal["text", "json"] = Field("text", validation_alias="PROFILE_LOG_FORMAT")
    access_log_enabled: bool = Field(True, validation_alias="PROFILE_ACCESS_LOG_ENABLED")
    health_probe_timeout_seconds: float = Field(
        2.0, validation_alias="PROFILE_HEALTH_PROBE_TIMEOUT_SECONDS"
    )
    preference_recall_max_context_messages: int = Field(
        3, validation_alias="PREFERENCE_RECALL_MAX_CONTEXT_MESSAGES"
    )
    preference_recall_max_preferences: int = Field(
        10, validation_alias="PREFERENCE_RECALL_MAX_PREFERENCES"
    )
    preference_recall_timeout_ms: int = Field(
        3000, validation_alias="PREFERENCE_RECALL_TIMEOUT_MS"
    )
    memory_message_max_content_chars: int = Field(
        12000, validation_alias="MEMORY_MESSAGE_MAX_CONTENT_CHARS"
    )

    # Runtime monitoring: tracemalloc is intentionally opt-in because allocation
    # tracing has measurable CPU/memory overhead and snapshots are expensive.
    memory_tracemalloc_enabled: bool = Field(
        False, validation_alias="PROFILE_MEMORY_TRACEMALLOC_ENABLED"
    )
    memory_tracemalloc_frames: int = Field(
        10, ge=1, le=50, validation_alias="PROFILE_MEMORY_TRACEMALLOC_FRAMES"
    )
    # 0 disables the RSS warning; set it to a container-aware alert threshold.
    memory_rss_warn_bytes: int = Field(0, ge=0, validation_alias="PROFILE_MEMORY_RSS_WARN_BYTES")

    i18n_default_language: str = Field("zh", validation_alias="I18N_DEFAULT_LANGUAGE")
    i18n_fallback_language: str = Field("zh", validation_alias="I18N_FALLBACK_LANGUAGE")
    i18n_supported_languages: str = Field("zh,en", validation_alias="I18N_SUPPORTED_LANGUAGES")
    i18n_locales_dir: str | None = Field(None, validation_alias="I18N_LOCALES_DIR")

    memory_auth_mode: Literal["direct", "gateway"] = Field(
        "direct", validation_alias="MEMORY_AUTH_MODE"
    )
    memory_auth_service_name: str = Field(
        "memory-profile",
        min_length=1,
        validation_alias="MEMORY_AUTH_SERVICE_NAME",
    )
    memory_auth_kill_switch_file: str | None = Field(
        None, validation_alias="MEMORY_AUTH_KILL_SWITCH_FILE"
    )
    memory_auth_jwks_url: str | None = Field(None, validation_alias="MEMORY_AUTH_JWKS_URL")
    # ACL rule key and hot-reload channel. Empty derives
    # acl:rules:<DB_NAME> / acl:rules:changed:<DB_NAME> to match identity's
    # write side; deployments sharing one Redis but owning separate databases
    # stay isolated (pub/sub channels are global across logical DBs).
    acl_rules_key: str = Field(default="", validation_alias="ACL_RULES_KEY")
    acl_rules_changed_channel: str = Field(
        default="",
        validation_alias="ACL_RULES_CHANGED_CHANNEL",
    )

    # Migrated extraction and attachment settings use the same keys and defaults as API.
    oss_endpoint: str = Field("", validation_alias="OSS_ENDPOINT")
    oss_access_key_id: str = Field("", validation_alias="OSS_ACCESS_KEY_ID")
    oss_access_key_secret: str = Field("", validation_alias="OSS_ACCESS_KEY_SECRET")
    oss_bucket_name: str = Field("", validation_alias="OSS_BUCKET_NAME")
    s3_region: str = Field("", validation_alias="S3_REGION")
    s3_access_key_id: str = Field("", validation_alias="S3_ACCESS_KEY_ID")
    s3_secret_access_key: str = Field("", validation_alias="S3_SECRET_ACCESS_KEY")
    s3_bucket_name: str = Field("", validation_alias="S3_BUCKET_NAME")
    s3_endpoint_url: str = Field("", validation_alias="S3_ENDPOINT_URL")
    minio_endpoint_url: str = Field("", validation_alias="MINIO_ENDPOINT_URL")
    minio_access_key_id: str = Field("", validation_alias="MINIO_ACCESS_KEY_ID")
    minio_secret_access_key: str = Field("", validation_alias="MINIO_SECRET_ACCESS_KEY")
    minio_bucket_name: str = Field("", validation_alias="MINIO_BUCKET_NAME")
    minio_region: str = Field("", validation_alias="MINIO_REGION")
    storage_type: str = Field("local", validation_alias="STORAGE_TYPE")
    file_path: str = Field("/files", validation_alias="FILE_PATH")
    file_local_server_url: str = Field(
        "http://localhost:8000/api", validation_alias="FILE_LOCAL_SERVER_URL"
    )
    bert_url: str = Field("", validation_alias="BERT_URL")
    statement_classifier_timeout_seconds: float = Field(
        10, validation_alias="STATEMENT_CLASSIFIER_TIMEOUT_SECONDS"
    )
    statement_type_classifier_model: str = Field(
        "", validation_alias="STATEMENT_TYPE_CLASSIFIER_MODEL"
    )
    statement_type_classifier_api_key: str = Field(
        "", validation_alias="STATEMENT_TYPE_CLASSIFIER_API_KEY"
    )
    temporal_type_classifier_model: str = Field(
        "", validation_alias="TEMPORAL_TYPE_CLASSIFIER_MODEL"
    )
    temporal_type_classifier_api_key: str = Field(
        "", validation_alias="TEMPORAL_TYPE_CLASSIFIER_API_KEY"
    )
    unsolved_reference_classifier_model: str = Field(
        "", validation_alias="UNSOLVED_REFERENCE_CLASSIFIER_MODEL"
    )
    unsolved_reference_classifier_api_key: str = Field(
        "", validation_alias="UNSOLVED_REFERENCE_CLASSIFIER_API_KEY"
    )
    extract_pruning_enabled: bool = Field(True, validation_alias="EXTRACT_PRUNING_ENABLED")
    extract_pruning_url: str = Field("", validation_alias="EXTRACT_PRUNING_URL")
    extract_pruning_api_key: str = Field("", validation_alias="EXTRACT_PRUNING_API_KEY")
    extract_pruning_model: str = Field("extract-pruning", validation_alias="EXTRACT_PRUNING_MODEL")
    extract_pruning_request_timeout_seconds: float = Field(
        60, validation_alias="EXTRACT_PRUNING_REQUEST_TIMEOUT_SECONDS"
    )
    trial_run_chat_history_rounds: int = Field(20, validation_alias="TRIAL_RUN_CHAT_HISTORY_ROUNDS")
    memory_output_dir: str = Field("logs/memory-output", validation_alias="MEMORY_OUTPUT_DIR")

    @field_validator(
        "extract_pruning_url", "extract_pruning_api_key", "extract_pruning_model", mode="before"
    )
    @classmethod
    def normalize_extract_pruning_text(cls, value: object) -> object:
        return value.strip() if isinstance(value, str) else value

    @field_validator("extract_pruning_enabled", mode="before")
    @classmethod
    def normalize_extract_pruning_enabled(cls, value: object) -> object:
        if isinstance(value, str):
            return value.strip().lower() == "true"
        return value

    @field_validator(
        "extract_pruning_request_timeout_seconds",
        "statement_classifier_timeout_seconds",
        mode="before",
    )
    @classmethod
    def normalize_extraction_timeout(cls, value: object) -> float:
        return max(0.1, float(value))

    @field_validator("trial_run_chat_history_rounds", mode="before")
    @classmethod
    def normalize_trial_history_rounds(cls, value: object) -> int:
        try:
            return max(0, int(value))
        except (TypeError, ValueError):
            logging.getLogger(__name__).warning(
                "Invalid TRIAL_RUN_CHAT_HISTORY_ROUNDS=%r; falling back to 20", value
            )
            return 20

    # 生成类用例（memory insight / user summary / interest distribution）走模型服务
    # invoke 接缝；凭据、渠道选路与 failover 都在模型服务侧（与 api 同口径）。
    model_service_base_url: str = Field(
        "http://127.0.0.1:8080", validation_alias="MODEL_SERVICE_BASE_URL"
    )
    # Scene continuity BERT probe used only by the scene/split-demo endpoint.
    # Its credential is separate from the extraction classifier/pruning clients.
    scene_continuity_url: str = Field("", validation_alias="SCENE_CONTINUITY_URL")
    scene_continuity_api_key: str = Field("", validation_alias="SCENE_CONTINUITY_API_KEY")
    scene_continuity_model: str = Field(
        "topic-shift-detector", validation_alias="SCENE_CONTINUITY_MODEL"
    )
    scene_continuity_timeout_seconds: float = Field(
        2.0, ge=0.1, validation_alias="SCENE_CONTINUITY_TIMEOUT_SECONDS"
    )
    emotion_url: str = Field("", validation_alias="FAST_WRITE_EMOTION_URL")
    emotion_api_key: SecretStr = Field(SecretStr(""), validation_alias="FAST_WRITE_EMOTION_API_KEY")
    emotion_model: str = Field("", validation_alias="FAST_WRITE_EMOTION_MODEL")
    emotion_http_timeout_seconds: float = Field(
        5.0, validation_alias="FAST_WRITE_EMOTION_HTTP_TIMEOUT_SECONDS"
    )
    emotion_total_timeout_seconds: float = Field(
        3.0, validation_alias="FAST_WRITE_EMOTION_TOTAL_TIMEOUT_SECONDS"
    )
    model_service_connect_timeout_seconds: float = Field(
        5.0, validation_alias="MODEL_SERVICE_INVOKE_CONNECT_TIMEOUT_SECONDS"
    )
    model_service_idle_timeout_seconds: float = Field(
        180.0, validation_alias="MODEL_SERVICE_INVOKE_IDLE_TIMEOUT_SECONDS"
    )
    model_service_write_timeout_seconds: float = Field(
        60.0, validation_alias="MODEL_SERVICE_INVOKE_WRITE_TIMEOUT_SECONDS"
    )
    model_service_pool_timeout_seconds: float = Field(
        5.0, validation_alias="MODEL_SERVICE_POOL_TIMEOUT_SECONDS"
    )
    model_service_max_connections: int = Field(
        100, validation_alias="MODEL_SERVICE_MAX_CONNECTIONS"
    )
    model_service_max_keepalive_connections: int = Field(
        20, validation_alias="MODEL_SERVICE_MAX_KEEPALIVE_CONNECTIONS"
    )
    #: East-west invoke protocol: ``http`` keeps the SSE/JSON invoke contract,
    #: ``grpc`` uses ModelInvokeService with the same frame semantics. The
    #: management-plane probe (``/internal/v1/models/validate``) stays HTTP, so
    #: ``MODEL_SERVICE_BASE_URL`` is still required in grpc mode.
    model_service_protocol: Literal["http", "grpc"] = Field(
        "http", validation_alias="MODEL_SERVICE_PROTOCOL"
    )
    model_service_grpc_target: str = Field(
        "dns:///model-service:9090", validation_alias="MODEL_SERVICE_GRPC_TARGET"
    )
    model_service_invoke_grpc_call_budget_seconds: float = Field(
        180.0,
        gt=0,
        validation_alias="MODEL_SERVICE_INVOKE_GRPC_CALL_BUDGET_SECONDS",
    )
    model_service_invoke_grpc_margin_seconds: float = Field(
        5.0, gt=0, validation_alias="MODEL_SERVICE_INVOKE_GRPC_MARGIN_SECONDS"
    )
    grpc_max_message_bytes: int = Field(
        67108864, gt=0, validation_alias="GRPC_MAX_MESSAGE_BYTES"
    )
    grpc_keepalive_time_ms: int = Field(
        30000, gt=0, validation_alias="GRPC_KEEPALIVE_TIME_MS"
    )
    grpc_keepalive_timeout_ms: int = Field(
        10000, gt=0, validation_alias="GRPC_KEEPALIVE_TIMEOUT_MS"
    )

    # 企业版配额和默认情绪策略由 memory-enterprise 持有。
    # 未配置服务或配额查询失败时，配额回落到社区免费版。
    memory_enterprise_base_url: str = Field("", validation_alias="MEMORY_ENTERPRISE_BASE_URL")
    memory_enterprise_timeout_seconds: float = Field(
        3.0, gt=0, validation_alias="MEMORY_ENTERPRISE_TIMEOUT_SECONDS"
    )
    #: Shared service credential sent as ``X-Internal-Token``. The same value is
    #: configured on memory-enterprise and memory-jobs; empty disables the call.
    memory_internal_token: SecretStr = Field(
        SecretStr(""), validation_alias="MEMORY_INTERNAL_TOKEN"
    )

    # 免费版额度：memory-profile 自己维护，变量名与 api 的 QUOTA_* 保持一致，
    # 一个部署值即可覆盖三个服务。企业版订阅值由 memory-enterprise 返回，
    # 不读这里的默认值。
    quota_memory_engine_quota: int = Field(1, ge=0, validation_alias="QUOTA_MEMORY_ENGINE_QUOTA")
    quota_end_user_memory_limit: int = Field(
        300, ge=0, validation_alias="QUOTA_END_USER_MEMORY_LIMIT"
    )
    quota_pre_user_memory_write_qps_limit: int = Field(
        50, ge=0, validation_alias="QUOTA_PRE_USER_MEMORY_WRITE_QPS_LIMIT"
    )

    # 缓存生成由 memory-jobs 的 Celery worker 执行：本进程只按任务名投递并等待结果，
    # 不注册任务、不启动 worker、不 import worker 的 Celery 应用（task-bridge-sdk 的接缝）。
    # 任务名、队列名与等待预算都是与 worker 注册表/路由、以及 api 侧调用预算绑定的契约，
    # 不做环境变量配置，见 src/infrastructure/task_bridge.py 的常量。
    #: 留空时由 task-bridge 从 CELERY_* / REDIS_* 派生（broker DB 3、backend DB 4）。
    task_bridge_broker_url: str | None = Field(
        None, validation_alias=AliasChoices("TASK_BRIDGE_BROKER_URL", "CELERY_BROKER_URL")
    )
    task_bridge_result_backend: str | None = Field(
        None,
        validation_alias=AliasChoices("TASK_BRIDGE_RESULT_BACKEND", "CELERY_RESULT_BACKEND"),
    )
    #: 兴趣分布缓存 TTL（api ``INTEREST_CACHE_EXPIRE`` 同值）。
    interest_cache_expire_seconds: int = Field(
        24 * 60 * 60, validation_alias="PROFILE_INTEREST_CACHE_EXPIRE_SECONDS"
    )
    migration_database_url: str | None = Field(
        None,
        validation_alias="PROFILE_MIGRATION_DATABASE_URL",
    )
    database_url: str | None = Field(
        None,
        validation_alias=AliasChoices("PROFILE_DATABASE_URL", "DATABASE_URL", "ASYNC_DATABASE_URL"),
    )
    database_host: str = Field(
        "localhost", validation_alias=AliasChoices("DATABASE_HOST", "POSTGRES_HOST", "DB_HOST")
    )
    database_port: int = Field(
        5432, validation_alias=AliasChoices("DATABASE_PORT", "POSTGRES_PORT", "DB_PORT")
    )
    database_user: str = Field(
        "postgres",
        validation_alias=AliasChoices(
            "DATABASE_USER", "DATABASE_USERNAME", "POSTGRES_USER", "DB_USER"
        ),
    )
    database_password: str = Field(
        "",
        validation_alias=AliasChoices("DATABASE_PASSWORD", "POSTGRES_PASSWORD", "DB_PASSWORD"),
    )
    # Single source for the database name; the same value scopes the derived
    # ACL rule names, which must match identity's DB_NAME-derived names.
    database_name: str = Field("postgres", validation_alias="DB_NAME")
    database_pool_size: int = Field(5, validation_alias="PROFILE_DATABASE_POOL_SIZE")
    database_max_overflow: int = Field(5, validation_alias="PROFILE_DATABASE_MAX_OVERFLOW")
    database_pool_timeout_seconds: float = Field(
        30.0, validation_alias="PROFILE_DATABASE_POOL_TIMEOUT_SECONDS"
    )
    database_pool_recycle_seconds: int = Field(
        1800, validation_alias="PROFILE_DATABASE_POOL_RECYCLE_SECONDS"
    )

    neo4j_uri: str = Field("bolt://localhost:7687", validation_alias="NEO4J_URI")
    neo4j_username: str = Field(
        "neo4j", validation_alias=AliasChoices("NEO4J_USERNAME", "NEO4J_USER")
    )
    neo4j_password: str = Field("", validation_alias="NEO4J_PASSWORD")
    neo4j_database: str | None = Field(None, validation_alias="NEO4J_DATABASE")
    neo4j_max_pool_size: int = Field(30, validation_alias="NEO4J_MAX_POOL_SIZE")
    neo4j_acquisition_timeout_seconds: float = Field(30.0, validation_alias="NEO4J_ACQ_TIMEOUT")
    neo4j_max_connection_lifetime_seconds: int = Field(
        3600, validation_alias="NEO4J_MAX_CONN_LIFETIME"
    )
    neo4j_connection_timeout_seconds: float = Field(30.0, validation_alias="NEO4J_CONN_TIMEOUT")

    redis_url: str | None = Field(None, validation_alias="REDIS_URL")
    redis_host: str = Field("localhost", validation_alias="REDIS_HOST")
    redis_port: int = Field(6379, validation_alias="REDIS_PORT")
    redis_password: str | None = Field(None, validation_alias="REDIS_PASSWORD")
    redis_db: int = Field(1, validation_alias="REDIS_DB")
    #: The API's Celery-result-backend DB; shared locks and dashboard throttling
    #: use this logical database.
    redis_db_celery_backend: int = Field(4, validation_alias="REDIS_DB_CELERY_BACKEND")
    redis_pool_size: int = Field(100, validation_alias="PROFILE_REDIS_POOL_SIZE")

    elasticsearch_host: str = Field("https://127.0.0.1", validation_alias="ELASTICSEARCH_HOST")
    elasticsearch_port: int = Field(9200, validation_alias="ELASTICSEARCH_PORT")
    elasticsearch_username: str = Field("elastic", validation_alias="ELASTICSEARCH_USERNAME")
    elasticsearch_password: str = Field("", validation_alias="ELASTICSEARCH_PASSWORD")
    elasticsearch_verify_certs: bool = Field(False, validation_alias="ELASTICSEARCH_VERIFY_CERTS")
    elasticsearch_ca_certs: str = Field("", validation_alias="ELASTICSEARCH_CA_CERTS")
    elasticsearch_request_timeout_seconds: float = Field(
        120.0, validation_alias="ELASTICSEARCH_REQUEST_TIMEOUT"
    )
    elasticsearch_retry_on_timeout: bool = Field(
        True, validation_alias="ELASTICSEARCH_RETRY_ON_TIMEOUT"
    )
    elasticsearch_max_retries: int = Field(10, validation_alias="ELASTICSEARCH_MAX_RETRIES")
    elasticsearch_connections_per_node: int = Field(
        20, validation_alias="PROFILE_ELASTICSEARCH_CONNECTIONS_PER_NODE"
    )
    #: Which backend serves graph reads (``ELASTIC`` / ``NEO4J``); the ported
    #: storage ``BackendFactory`` matches this value directly, like the host.
    memory_read_backend: Literal["ELASTIC", "NEO4J"] = Field(
        "ELASTIC", validation_alias="MEMORY_READ_BACKEND"
    )

    # ── File upload (host ``POST /v1/memory/files/upload``) ──────────────────
    #: 上传大小上限；与 api 的 ``MAX_FILE_SIZE`` 同值、同环境变量。
    max_file_size: int = Field(52428800, ge=1, validation_alias="MAX_FILE_SIZE")
    #: 上传由独立 file-service 处理；试运行和聊天的附件读取仍使用公共存储包。
    file_service_base_url: str = Field("", validation_alias="FILE_SERVICE_BASE_URL")
    #: Shared service credential sent as ``X-File-Service-Token``; file-service
    #: compares it against its own ``FILE_SERVICE_INTERNAL_TOKEN``.
    file_service_internal_token: SecretStr = Field(
        SecretStr(""), validation_alias="FILE_SERVICE_INTERNAL_TOKEN"
    )
    file_service_read_timeout_seconds: float = Field(
        30.0, gt=0, validation_alias="FILE_SERVICE_READ_TIMEOUT_SECONDS"
    )
    #: 上传写预算；大文件传输必须留足时间。
    file_service_write_timeout_seconds: float = Field(
        300.0, gt=0, validation_alias="FILE_SERVICE_WRITE_TIMEOUT_SECONDS"
    )

    # ── Service-to-service ───────────────────────────────────────────────────
    # memory-enterprise / file-service calls authenticate with the static shared
    # tokens above (``MEMORY_INTERNAL_TOKEN`` and ``FILE_SERVICE_INTERNAL_TOKEN``),
    # not with a signed internal JWT.

    @field_validator("memory_read_backend", mode="before")
    @classmethod
    def normalize_read_backend(cls, value: str) -> str:
        normalized = value.strip().upper()
        return "ELASTIC" if normalized == "ELASTICSEARCH" else normalized

    #: Allow the Elasticsearch index ensure step to rebuild a *newer* index from an
    #: older definition (host ``ES_ALLOW_DOWNGRADE``); off by default.
    es_allow_downgrade: bool = Field(False, validation_alias="ES_ALLOW_DOWNGRADE")
    #: Confirm/update the storage indexes (Elasticsearch aliases + Neo4j indexes)
    #: at startup, like the host does in ``main.py``. Off by default so unit tests
    #: and offline tooling never touch a real cluster; deployments opt in.
    storage_index_bootstrap: bool = Field(
        False, validation_alias="PROFILE_STORAGE_INDEX_BOOTSTRAP"
    )

    @field_validator("model_service_base_url")
    @classmethod
    def validate_model_service_base_url(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("MODEL_SERVICE_BASE_URL must be an absolute HTTP(S) URL")
        if parsed.query or parsed.fragment:
            raise ValueError("MODEL_SERVICE_BASE_URL must not contain query or fragment")
        return value

    @model_validator(mode="after")
    def validate_model_service_grpc(self) -> ProfileSettings:
        """gRPC invoke needs a target and a margin that cannot starve the call."""

        if self.model_service_protocol != "grpc":
            return self
        if not self.model_service_grpc_target.strip():
            raise ValueError(
                "MODEL_SERVICE_GRPC_TARGET must be set when MODEL_SERVICE_PROTOCOL=grpc"
            )
        if (
            self.model_service_invoke_grpc_margin_seconds
            >= self.model_service_invoke_grpc_call_budget_seconds
        ):
            raise ValueError(
                "MODEL_SERVICE_INVOKE_GRPC_MARGIN_SECONDS must be smaller than "
                "MODEL_SERVICE_INVOKE_GRPC_CALL_BUDGET_SECONDS"
            )
        return self

    @field_validator("emotion_http_timeout_seconds", "emotion_total_timeout_seconds")
    @classmethod
    def normalize_emotion_timeout(cls, value: float) -> float:
        return max(0.1, value)

    @field_validator("memory_enterprise_base_url")
    @classmethod
    def validate_memory_enterprise_base_url(cls, value: str) -> str:
        if not value:
            return value
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("MEMORY_ENTERPRISE_BASE_URL must be an absolute HTTP(S) URL")
        if parsed.query or parsed.fragment:
            raise ValueError("MEMORY_ENTERPRISE_BASE_URL must not contain query or fragment")
        return value

    @field_validator("file_service_base_url")
    @classmethod
    def validate_file_service_base_url(cls, value: str) -> str:
        if not value:
            return value
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("FILE_SERVICE_BASE_URL must be an absolute HTTP(S) URL")
        if parsed.query or parsed.fragment:
            raise ValueError("FILE_SERVICE_BASE_URL must not contain query or fragment")
        return value

    @field_validator("log_level", mode="before")
    @classmethod
    def normalize_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @model_validator(mode="after")
    def validate_auth_configuration(self) -> ProfileSettings:
        if self.memory_auth_mode == "gateway" and not self.memory_auth_jwks_url:
            raise ValueError("MEMORY_AUTH_MODE=gateway requires MEMORY_AUTH_JWKS_URL")
        return self

    @field_validator("port")
    @classmethod
    def validate_port(cls, value: int) -> int:
        if not 1 <= value <= 65535:
            raise ValueError("PROFILE_PORT must be between 1 and 65535")
        return value

    @property
    def i18n_language_list(self) -> list[str]:
        return [
            language.strip()
            for language in self.i18n_supported_languages.split(",")
            if language.strip()
        ]

    @property
    def async_database_url(self) -> str:
        if self.database_url:
            return _as_asyncpg_url(self.database_url)
        user = quote_plus(self.database_user)
        password = quote_plus(self.database_password)
        auth = f"{user}:{password}" if self.database_password else user
        return (
            f"postgresql+asyncpg://{auth}@{self.database_host}:"
            f"{self.database_port}/{self.database_name}"
        )

    @property
    def alembic_database_url(self) -> str:
        """Use optional DDL credentials without sharing the runtime read-only engine."""

        if self.migration_database_url:
            return _as_asyncpg_url(self.migration_database_url)
        return self.async_database_url

    @property
    def resolved_redis_url(self) -> str:
        if self.redis_url:
            return self.redis_url
        password = f":{quote_plus(self.redis_password)}@" if self.redis_password else ""
        return f"redis://{password}{self.redis_host}:{self.redis_port}/{self.redis_db}"

    @property
    def memory_write_redis_url(self) -> str:
        """Redis URL of the business DB shared by all ``memory_write:*`` locks."""

        return self.resolved_redis_url

    @property
    def dashboard_redis_url(self) -> str:
        """Redis URL of the Celery-backend DB used for dashboard throttles."""

        if self.redis_url:
            return _redis_url_with_db(self.redis_url, self.redis_db_celery_backend)
        password = f":{quote_plus(self.redis_password)}@" if self.redis_password else ""
        return (
            f"redis://{password}{self.redis_host}:{self.redis_port}/"
            f"{self.redis_db_celery_backend}"
        )

    def _deployment_scoped_name(self, explicit: str, base: str, env_name: str) -> str:
        """Resolve a deployment-scoped Redis name from an override or DB_NAME."""

        explicit = explicit.strip()
        if explicit:
            if any(ch.isspace() for ch in explicit):
                raise ValueError(f"{env_name} must not contain whitespace")
            return explicit
        db_name = self.database_name.strip()
        if not db_name or any(ch.isspace() for ch in db_name):
            raise ValueError(f"DB_NAME must be non-empty without whitespace to derive {env_name}")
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
    def elasticsearch_hosts(self) -> list[str]:
        host = self.elasticsearch_host.rstrip("/")
        parsed = urlparse(host)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("ELASTICSEARCH_HOST must be an absolute HTTP(S) URL")
        if parsed.port is not None:
            return [host]
        return [f"{host}:{self.elasticsearch_port}"]

    def get_memory_output_path(self, filename: str = "") -> str:
        """
        Get the full path for memory module output files.

        Args:
            filename: Optional filename to append to the output directory

        Returns:
            Full path to the output file or directory
        """
        base_path = Path(self.memory_output_dir)
        if filename:
            return str(base_path / filename)
        return str(base_path)

    def ensure_memory_output_dir(self) -> None:
        """
        Ensure the memory output directory exists.
        Creates the directory if it doesn't exist.
        """
        output_dir = Path(self.memory_output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
