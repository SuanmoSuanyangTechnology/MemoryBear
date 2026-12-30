"""Immutable configuration for the memory-jobs worker processes."""

from __future__ import annotations

from pathlib import Path
from typing import Literal
from urllib.parse import quote_plus, urlparse, urlsplit, urlunsplit

from pydantic import AliasChoices, ConfigDict, Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings
from sqlalchemy.engine import make_url
from task_bridge.mem_router import MAX_PRIORITY, QueueName


def _as_sync_postgres_url(value: str) -> str:
    """Normalize any PostgreSQL URL, including an asyncpg one, to the sync driver.

    Shared infrastructure env files hand the same ``DATABASE_URL`` to every
    service, and it may be spelled ``postgresql+asyncpg``. Workers deliberately
    run on the blocking driver, so the URL is rewritten instead of rejected.
    """

    url = make_url(value)
    if url.get_backend_name() not in {"postgres", "postgresql"}:
        raise ValueError("PostgreSQL URL required")
    return url.set(drivername="postgresql+psycopg").render_as_string(hide_password=False)


def _redis_url_with_db(url: str, db: int) -> str:
    """Return ``url`` pointing at Redis logical database ``db``."""

    parsed = urlsplit(url)
    if parsed.scheme not in {"redis", "rediss"} or not parsed.hostname:
        raise ValueError("REDIS_URL must be an absolute redis:// or rediss:// URL")
    return urlunsplit((parsed.scheme, parsed.netloc, f"/{db}", parsed.query, parsed.fragment))


class JobsSettings(BaseSettings):
    """All knobs of the worker/beat process, resolved once at import time.

    Environment names intentionally reuse the shared names used by the API
    (``DATABASE_*``, ``REDIS_*``, ``ELASTICSEARCH_*``, ``NEO4J_*``) so the same
    deployment config can be injected into every service. Service-only switches
    are prefixed with ``JOBS_``.
    """

    model_config = ConfigDict(frozen=True, extra="ignore", case_sensitive=False)

    service_name: str = Field("memory-jobs", validation_alias="JOBS_SERVICE_NAME")
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"] = Field(
        "INFO", validation_alias="JOBS_LOG_LEVEL"
    )
    log_format: Literal["text", "json"] = Field("text", validation_alias="JOBS_LOG_FORMAT")
    #: Probe PostgreSQL/Redis/Elasticsearch/Neo4j once per worker at startup
    #: (``worker_ready``, so it runs for every pool including ``threads``).
    #: Opt-in: a transient dependency outage should not keep workers from
    #: booting and picking up work once the dependency recovers.
    startup_dependency_check: bool = Field(
        False, validation_alias="JOBS_STARTUP_DEPENDENCY_CHECK"
    )
    #: Per-request timeout for dependency probes. Probes must stay far below
    #: task timeouts and container probe deadlines even when a dependency is
    #: unreachable (the shared client may retry for minutes on real traffic).
    #: Only the Elasticsearch ping uses this value; the other clients carry
    #: their own production timeouts, so ``dependency_health()`` can exceed a
    #: container probe deadline on a black-holed dependency.
    healthcheck_timeout_seconds: float = Field(
        3.0, gt=0, validation_alias="JOBS_HEALTHCHECK_TIMEOUT_SECONDS"
    )
    #: Hard wall-clock budget for the whole ``python -m src.healthcheck`` probe
    #: (all four checks, sequentially). On expiry the CLI exits 1 by itself, so
    #: the container deadline only has to cover this budget plus interpreter
    #: start-up.
    healthcheck_deadline_seconds: float = Field(
        30.0, gt=0, validation_alias="JOBS_HEALTHCHECK_DEADLINE_SECONDS"
    )

    # ---------------------------------------------------------------- PostgreSQL
    database_url: str | None = Field(
        None,
        validation_alias=AliasChoices("JOBS_DATABASE_URL", "DATABASE_URL", "ASYNC_DATABASE_URL"),
    )
    database_host: str = Field(
        "localhost", validation_alias=AliasChoices("DATABASE_HOST", "DB_HOST", "POSTGRES_HOST")
    )
    database_port: int = Field(
        5432, validation_alias=AliasChoices("DATABASE_PORT", "DB_PORT", "POSTGRES_PORT")
    )
    database_user: str = Field(
        "postgres",
        validation_alias=AliasChoices(
            "DATABASE_USER", "DATABASE_USERNAME", "DB_USER", "POSTGRES_USER"
        ),
    )
    database_password: str = Field(
        "", validation_alias=AliasChoices("DATABASE_PASSWORD", "DB_PASSWORD", "POSTGRES_PASSWORD")
    )
    database_name: str = Field(
        "postgres",
        validation_alias=AliasChoices("DATABASE_NAME", "DB_NAME", "POSTGRES_DB"),
    )
    database_pool_size: int = Field(5, ge=1, validation_alias="JOBS_DATABASE_POOL_SIZE")
    database_max_overflow: int = Field(10, ge=0, validation_alias="JOBS_DATABASE_MAX_OVERFLOW")
    database_pool_timeout_seconds: float = Field(
        30.0, gt=0, validation_alias="JOBS_DATABASE_POOL_TIMEOUT_SECONDS"
    )
    database_pool_recycle_seconds: int = Field(
        1800, ge=0, validation_alias="JOBS_DATABASE_POOL_RECYCLE_SECONDS"
    )
    database_connect_timeout_seconds: int = Field(
        10, ge=1, validation_alias="JOBS_DATABASE_CONNECT_TIMEOUT_SECONDS"
    )
    database_statement_timeout_ms: int = Field(
        60000, ge=1, validation_alias="JOBS_DATABASE_STATEMENT_TIMEOUT_MS"
    )
    database_lock_timeout_ms: int = Field(
        15000, ge=1, validation_alias="JOBS_DATABASE_LOCK_TIMEOUT_MS"
    )

    # --------------------------------------------------------------------- Redis
    redis_url: str | None = Field(
        None, validation_alias=AliasChoices("JOBS_REDIS_URL", "REDIS_URL")
    )
    redis_host: str = Field("localhost", validation_alias="REDIS_HOST")
    redis_port: int = Field(6379, validation_alias="REDIS_PORT")
    redis_password: str = Field("", validation_alias="REDIS_PASSWORD")
    redis_db: int = Field(1, ge=0, validation_alias="REDIS_DB")
    redis_pool_size: int = Field(100, ge=1, validation_alias="JOBS_REDIS_POOL_SIZE")
    redis_socket_timeout_seconds: float = Field(
        30.0, gt=0, validation_alias="JOBS_REDIS_SOCKET_TIMEOUT_SECONDS"
    )
    redis_connect_timeout_seconds: float = Field(
        5.0, gt=0, validation_alias="JOBS_REDIS_CONNECT_TIMEOUT_SECONDS"
    )

    # -------------------------------------------------------------------- Celery
    #: Optional full broker/pool override. Do NOT also export bare
    #: ``BROKER_URL`` / ``RESULT_BACKEND``: Celery's CLI (Click) claims those.
    celery_broker_url: str | None = Field(None, validation_alias="CELERY_BROKER_URL")
    celery_result_backend: str | None = Field(None, validation_alias="CELERY_RESULT_BACKEND")
    #: Logical Redis DBs for the broker and result backend. They must match the
    #: API's values (defaults 3 and 4) so both services talk to the same queues.
    redis_db_celery_broker: int = Field(3, ge=0, validation_alias="REDIS_DB_CELERY_BROKER")
    redis_db_celery_backend: int = Field(4, ge=0, validation_alias="REDIS_DB_CELERY_BACKEND")
    #: AMQP ``x-max-priority`` for the queues this service declares. On RabbitMQ
    #: the message priority only orders anything when the queue carries this
    #: argument, and every app declaring the queue must pass the same value —
    #: a mismatch makes the declaration fail with ``PRECONDITION_FAILED``.
    task_queue_max_priority: int = Field(
        MAX_PRIORITY, ge=0, le=255, validation_alias="JOBS_TASK_QUEUE_MAX_PRIORITY"
    )
    #: This service's own queue. It is not one of the API's queue names: an
    #: unrouted task must never land where an API worker would receive it.
    task_default_queue: str = Field(
        QueueName.MEMORY_JOBS.value, validation_alias="JOBS_TASK_DEFAULT_QUEUE"
    )
    #: Comma-separated modules that contribute edition-specific jobs, domain
    #: wirings, routes, beat entries and result serializers (for example
    #: ``enterprise_ext.memory_jobs`` in the enterprise build). Empty is the
    #: open build. A configured module must import.
    jobs_extension_modules: str = Field("", validation_alias="JOBS_EXTENSION_MODULES")
    task_time_limit_seconds: int = Field(3600, ge=1, validation_alias="JOBS_TASK_TIME_LIMIT")
    task_soft_time_limit_seconds: int = Field(
        3000, ge=1, validation_alias="JOBS_TASK_SOFT_TIME_LIMIT"
    )
    task_acks_late: bool = Field(True, validation_alias="JOBS_TASK_ACKS_LATE")
    task_reject_on_worker_lost: bool = Field(
        True, validation_alias="JOBS_TASK_REJECT_ON_WORKER_LOST"
    )
    worker_prefetch_multiplier: int = Field(
        1, ge=0, validation_alias="JOBS_WORKER_PREFETCH_MULTIPLIER"
    )
    #: Share one result backend across all worker threads. Celery's default
    #: keeps a thread-local backend, which under --pool=threads means one Redis
    #: client plus one connection pool *per thread*. RedisBackend is safe to
    #: share: redis-py clients/pools are thread-safe and the backend's own
    #: result cache (kombu LRUCache) holds an RLock. Not a Celery default key,
    #: so it only takes effect through ``conf.update`` in ``celery_app``.
    result_backend_thread_safe: bool = Field(
        True, validation_alias="JOBS_RESULT_BACKEND_THREAD_SAFE"
    )
    worker_send_task_events: bool = Field(True, validation_alias="JOBS_WORKER_SEND_TASK_EVENTS")
    task_send_sent_event: bool = Field(True, validation_alias="JOBS_TASK_SEND_SENT_EVENT")
    result_expires_seconds: int = Field(3600, ge=0, validation_alias="JOBS_RESULT_EXPIRES")

    free_end_user_memory_limit: float = Field(
        300, validation_alias="QUOTA_END_USER_MEMORY_LIMIT", allow_inf_nan=False
    )
    forget_scan_interval_minutes: int = Field(
        5, ge=1, validation_alias="FORGET_SCAN_INTERVAL_MINUTES"
    )

    # ---------------------------------------------------------- GDS topology
    gds_topology_scan_interval_minutes: int = Field(
        60, ge=1, validation_alias="GDS_TOPOLOGY_SCAN_INTERVAL_MINUTES"
    )
    gds_topology_active_hours: int = Field(
        2, ge=1, validation_alias="GDS_TOPOLOGY_ACTIVE_HOURS"
    )
    gds_topology_inflight_ttl_sec: int = Field(
        86400, ge=1, validation_alias="GDS_TOPOLOGY_INFLIGHT_TTL_SEC"
    )

    workspace_statistics_scan_hour: int = Field(
        17, ge=0, le=23, validation_alias="WORKSPACE_STATISTICS_SCAN_HOUR"
    )
    workspace_statistics_scan_minute: int = Field(
        0, ge=0, le=59, validation_alias="WORKSPACE_STATISTICS_SCAN_MINUTE"
    )
    memory_read_backend: str = Field("ELASTIC", validation_alias="MEMORY_READ_BACKEND")

    user_tag_refresh_hour: int = Field(18, ge=0, le=23, validation_alias="USER_TAG_REFRESH_HOUR")
    user_tag_refresh_minute: int = Field(
        30, ge=0, le=59, validation_alias="USER_TAG_REFRESH_MINUTE"
    )
    # Daily expired temporary end-user cleanup, reusing the API's names (UTC).
    expired_end_user_scan_enabled: bool = Field(
        True, validation_alias="JOBS_EXPIRED_END_USER_SCAN_ENABLED"
    )
    expired_end_user_scan_hour: int = Field(
        17, ge=0, le=23, validation_alias="EXPIRED_END_USER_SCAN_HOUR"
    )
    expired_end_user_scan_minute: int = Field(
        0, ge=0, le=59, validation_alias="EXPIRED_END_USER_SCAN_MINUTE"
    )
    # Daily draft end-user cleanup, reusing the API's hour (UTC).
    draft_data_clean_enabled: bool = Field(
        True, validation_alias="JOBS_DRAFT_DATA_CLEAN_ENABLED"
    )
    draft_data_clean_hour: int = Field(
        16, ge=0, le=23, validation_alias="DRAFT_DATA_CLEAN_HOUR"
    )

    # Daily workspace memory totals, using the original API schedule (UTC).
    memory_increment_hour: int = Field(2, ge=0, le=23, validation_alias="MEMORY_INCREMENT_HOUR")
    memory_increment_minute: int = Field(0, ge=0, le=59, validation_alias="MEMORY_INCREMENT_MINUTE")

    # ------------------------------------------------- profile cache periodic scan
    #: The scanner dispatches ``memory_jobs.profile_cache.generate`` for users
    #: whose insight/summary cache is stale. Hour/minute and the freshness window
    #: reuse the API's names and defaults, so cutting the API's
    #: ``regenerate-memory-cache`` beat entry over needs no new config.
    #: Times are UTC (the app pins ``timezone="UTC"``).
    profile_cache_scan_enabled: bool = Field(
        True, validation_alias="JOBS_PROFILE_CACHE_SCAN_ENABLED"
    )
    memory_cache_regeneration_hour: int = Field(
        18, ge=0, le=23, validation_alias="MEMORY_CACHE_REGENERATION_HOUR"
    )
    memory_cache_regeneration_minute: int = Field(
        0, ge=0, le=59, validation_alias="MEMORY_CACHE_REGENERATION_MINUTE"
    )
    memory_cache_fresh_hours: int = Field(
        72, ge=1, validation_alias="MEMORY_CACHE_FRESH_HOURS"
    )
    #: Candidates per page in any periodic sweep. Bounds the worker's memory on
    #: a large workspace and keeps each read scope short.
    scan_page_size: int = Field(
        500, ge=1, le=10_000, validation_alias="JOBS_SCAN_PAGE_SIZE"
    )
    metadata_migration_enabled: bool = Field(
        False, validation_alias="JOBS_METADATA_MIGRATION_ENABLED"
    )
    metadata_migration_page_size: int = Field(
        100, ge=1, le=10_000, validation_alias="JOBS_METADATA_MIGRATION_PAGE_SIZE"
    )
    metadata_migration_interval_minutes: int = Field(
        60, ge=1, le=7 * 24 * 60, validation_alias="JOBS_METADATA_MIGRATION_INTERVAL_MINUTES"
    )
    metadata_migration_circuit_breaker_seconds: int = Field(
        10800, ge=1, le=7 * 24 * 60 * 60,
        validation_alias="JOBS_METADATA_MIGRATION_CIRCUIT_BREAKER_SECONDS",
    )
    # ------------------------------------------------ scene summary and idle scan
    scene_summary_scan_enabled: bool = Field(
        True, validation_alias="JOBS_SCENE_SUMMARY_SCAN_ENABLED"
    )
    memory_message_max_content_chars: int = Field(
        12000, ge=1, validation_alias="MEMORY_MESSAGE_MAX_CONTENT_CHARS"
    )
    #: Batch size handed to one embedding invoke (API parity:
    #: ``EMBEDDING_BATCH_SIZE``, default 10).
    embedding_batch_size: int = Field(
        10, ge=1, validation_alias="EMBEDDING_BATCH_SIZE"
    )

    @field_validator("memory_message_max_content_chars", mode="before")
    @classmethod
    def clamp_memory_message_chars(cls, value: object) -> int:
        # The API clamps non-positive values before constructing its settings.
        return max(1, int(value))

    @field_validator("extract_snapshot_enabled", mode="before")
    @classmethod
    def normalize_extract_snapshot_enabled(cls, value: object) -> object:
        # API parity: only the literal "true" (case-insensitive) enables snapshots.
        if isinstance(value, str):
            return value.strip().lower() == "true"
        return value

    # ------------------------------------------------ scene community daily scan
    scene_community_scan_enabled: bool = Field(
        True, validation_alias="JOBS_SCENE_COMMUNITY_SCAN_ENABLED"
    )
    scene_community_scan_hour_utc: int = Field(
        20, ge=0, le=23, validation_alias="JOBS_SCENE_COMMUNITY_SCAN_HOUR_UTC"
    )
    scene_community_scan_minute_utc: int = Field(
        0, ge=0, le=59, validation_alias="JOBS_SCENE_COMMUNITY_SCAN_MINUTE_UTC"
    )
    ai_personality_extraction_hour: int = Field(
        19, ge=0, le=23, validation_alias="AI_PERSONALITY_EXTRACTION_HOUR"
    )
    ai_personality_extraction_minute: int = Field(
        0, ge=0, le=59, validation_alias="AI_PERSONALITY_EXTRACTION_MINUTE"
    )
    implicit_emotions_update_hour: int = Field(
        2, ge=0, le=23, validation_alias="IMPLICIT_EMOTIONS_UPDATE_HOUR"
    )
    implicit_emotions_update_minute: int = Field(
        0, ge=0, le=59, validation_alias="IMPLICIT_EMOTIONS_UPDATE_MINUTE"
    )

    # ------------------------------------------------ interest distribution cache
    #: TTL of the interest-distribution cache the pre-warm units write. Shares
    #: its env name with memory-profile, which writes the same key from the
    #: online path, so both writers expire entries at the same moment.
    interest_cache_expire_seconds: int = Field(
        24 * 60 * 60,
        ge=1,
        validation_alias=AliasChoices(
            "JOBS_INTEREST_CACHE_EXPIRE_SECONDS", "PROFILE_INTEREST_CACHE_EXPIRE_SECONDS"
        ),
    )

    # ------------------------------------------------------------- fast write
    #: GPUStack emotion classifier for the fast-write branch: the full
    #: ``/model/proxy/predict`` path, same env name as the API's
    #: ``FAST_WRITE_EMOTION_URL``. Empty disables the branch: a missing service
    #: must never be faked as ``neutral``.
    fast_write_emotion_url: str = Field(
        "", validation_alias="FAST_WRITE_EMOTION_URL"
    )
    #: BERT rerank endpoint shared by the normal-write small classifiers (same
    #: alias as the API's ``BERT_URL``).
    bert_url: str = Field("", validation_alias="BERT_URL")
    #: Normal-write message pruning model (same env names as the API).
    extract_pruning_enabled: bool = Field(
        True, validation_alias="EXTRACT_PRUNING_ENABLED"
    )
    extract_pruning_url: str = Field("", validation_alias="EXTRACT_PRUNING_URL")
    extract_pruning_api_key: str = Field(
        "", validation_alias="EXTRACT_PRUNING_API_KEY"
    )
    extract_pruning_model: str = Field(
        "extract-pruning", validation_alias="EXTRACT_PRUNING_MODEL"
    )
    extract_pruning_request_timeout_seconds: float = Field(
        60.0,
        ge=0.1,
        validation_alias="EXTRACT_PRUNING_REQUEST_TIMEOUT_SECONDS",
    )
    #: Statement three-way classifier small models (reuse BERT_URL).
    statement_classifier_timeout_seconds: float = Field(
        10.0, ge=0.1, validation_alias="STATEMENT_CLASSIFIER_TIMEOUT_SECONDS"
    )
    statement_type_classifier_api_key: str = Field(
        "", validation_alias="STATEMENT_TYPE_CLASSIFIER_API_KEY"
    )
    statement_type_classifier_model: str = Field(
        "", validation_alias="STATEMENT_TYPE_CLASSIFIER_MODEL"
    )
    temporal_type_classifier_api_key: str = Field(
        "", validation_alias="TEMPORAL_TYPE_CLASSIFIER_API_KEY"
    )
    temporal_type_classifier_model: str = Field(
        "", validation_alias="TEMPORAL_TYPE_CLASSIFIER_MODEL"
    )
    unsolved_reference_classifier_api_key: str = Field(
        "", validation_alias="UNSOLVED_REFERENCE_CLASSIFIER_API_KEY"
    )
    unsolved_reference_classifier_model: str = Field(
        "", validation_alias="UNSOLVED_REFERENCE_CLASSIFIER_MODEL"
    )
    #: API parity: local directory for memory-module debug outputs
    #: (``dedup_entity_output.txt``).
    memory_output_dir: str = Field(
        "logs/memory-output", validation_alias="MEMORY_OUTPUT_DIR"
    )
    #: API parity: dump each extraction stage's JSON snapshot to shared storage.
    extract_snapshot_enabled: bool = Field(
        False, validation_alias="EXTRACT_SNAPSHOT_ENABLED"
    )
    #: File upload / multimodal preprocessing settings (shared with the API).
    max_file_size: int = Field(52428800, validation_alias="MAX_FILE_SIZE")
    file_local_server_url: str = Field(
        "http://localhost:8000/api", validation_alias="FILE_LOCAL_SERVER_URL"
    )
    #: Independent file-service (owns file_metadata + storage backend).
    file_service_base_url: str = Field(
        "", validation_alias="FILE_SERVICE_BASE_URL"
    )
    file_service_internal_token: SecretStr = Field(
        SecretStr(""), validation_alias="FILE_SERVICE_INTERNAL_TOKEN"
    )
    #: Legacy single-budget knob (URL lookup); kept for deployment parity.
    file_service_timeout_seconds: float = Field(
        5.0, gt=0, validation_alias="FILE_SERVICE_TIMEOUT_SECONDS"
    )
    file_service_read_timeout_seconds: float = Field(
        30.0, gt=0, validation_alias="FILE_SERVICE_READ_TIMEOUT_SECONDS"
    )
    file_service_write_timeout_seconds: float = Field(
        300.0, gt=0, validation_alias="FILE_SERVICE_WRITE_TIMEOUT_SECONDS"
    )
    #: Free-plan memory quota; used by permanent-memory slot allocation when
    #: memory-enterprise is absent.
    quota_end_user_memory_limit: float = Field(
        300, validation_alias="QUOTA_END_USER_MEMORY_LIMIT"
    )
    fast_write_emotion_api_key: str = Field(
        "", validation_alias="FAST_WRITE_EMOTION_API_KEY"
    )
    fast_write_emotion_model: str = Field(
        "", validation_alias="FAST_WRITE_EMOTION_MODEL"
    )
    fast_write_emotion_timeout_seconds: float = Field(
        5.0, gt=0, validation_alias="FAST_WRITE_EMOTION_HTTP_TIMEOUT_SECONDS"
    )
    #: API parity: the whole emotion branch's wall-clock budget
    #: (``FAST_WRITE_EMOTION_TOTAL_TIMEOUT_SECONDS``, 3 s by default). This is
    #: tighter than the HTTP client timeout, so a slow BERT degrades the same way
    #: it does in the API instead of holding the fast-write unit for the full
    #: request timeout.
    fast_write_emotion_total_timeout_seconds: float = Field(
        3.0, gt=0, validation_alias="FAST_WRITE_EMOTION_TOTAL_TIMEOUT_SECONDS"
    )
    #: Scene-continuity rerank endpoint; the fast task asks it whether the new
    #: message starts a new scene. Empty means the branch degrades to the
    #: synchronous rules (``BERT_FAILED_CONTINUE``), exactly like the API.
    scene_continuity_url: str = Field("", validation_alias="SCENE_CONTINUITY_URL")
    scene_continuity_api_key: str = Field(
        "", validation_alias="SCENE_CONTINUITY_API_KEY"
    )
    scene_continuity_model: str = Field(
        "topic-shift-detector", validation_alias="SCENE_CONTINUITY_MODEL"
    )
    scene_continuity_timeout_seconds: float = Field(
        2.0, gt=0, validation_alias="SCENE_CONTINUITY_TIMEOUT_SECONDS"
    )
    #: Whole scene branch's wall clock: BERT and the LLM fallback share it, so a
    #: slow scene decision can never stall the fast-write unit.
    fast_write_scene_total_timeout_seconds: float = Field(
        5.0, gt=0, validation_alias="FAST_WRITE_SCENE_TOTAL_TIMEOUT_SECONDS"
    )
    #: Semantic fallback for a failed scene-continuity call. Bounds one call; the
    #: total above bounds the fallback as a whole.
    fast_write_scene_llm_timeout_seconds: float = Field(
        3.0, gt=0, validation_alias="FAST_WRITE_SCENE_LLM_TIMEOUT_SECONDS"
    )
    #: Attempts after the first, shared by call failures and rejected answers.
    fast_write_scene_llm_max_retries: int = Field(
        10, ge=0, validation_alias="FAST_WRITE_SCENE_LLM_MAX_RETRIES"
    )
    #: Deployment mode shared with the API. ``community`` probes the ontology
    #: tables before an agent/workflow preference lookup; any other value
    #: assumes ontology support.
    deployment_mode: str = Field("community", validation_alias="DEPLOYMENT_MODE")
    #: Preference side-branch time budgets, same env names/defaults as the API.
    preference_gate_timeout_seconds: float = Field(
        3.0,
        gt=0,
        validation_alias="PREFERENCE_GATE_TIMEOUT_SECONDS",
    )
    preference_write_timeout_seconds: float = Field(
        300.0,
        gt=0,
        validation_alias="PREFERENCE_WRITE_TIMEOUT_SECONDS",
    )

    # ------------------------------------------------------------ model service
    #: 生成类任务走模型服务 invoke 接缝；凭据、渠道选路与 failover 都在模型服务侧。
    #: 变量名与 memory-profile 完全一致，两个服务可共用同一份环境变量。
    model_service_base_url: str = Field(
        "http://127.0.0.1:8080", validation_alias="MODEL_SERVICE_BASE_URL"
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
    #: ``grpc`` uses ModelInvokeService with the same frame semantics. Both
    #: services share these names (see MODEL_SERVICE_PROTOCOL in mem-knowledge).
    model_service_protocol: Literal["http", "grpc"] = Field(
        "http", validation_alias="MODEL_SERVICE_PROTOCOL"
    )
    model_service_grpc_target: str = Field(
        "dns:///model-service:9090", validation_alias="MODEL_SERVICE_GRPC_TARGET"
    )
    #: RPC deadline for one non-stream call (llm/embedding/rerank); streaming
    #: keeps the idle budget instead. Must stay above the margin.
    model_service_invoke_grpc_call_budget_seconds: float = Field(
        180.0,
        gt=0,
        validation_alias="MODEL_SERVICE_INVOKE_GRPC_CALL_BUDGET_SECONDS",
    )
    #: Response-trip/orchestration reserve kept off the RPC deadline.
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

    # ------------------------------------------------------ dispatch admission
    #: Periodic sweep of the dispatch-admission layer: expire attempts whose
    #: result is unknown, re-arm units with queued-but-idle work and wake them.
    #: Producers admit submissions through the same ``task_bridge.mem_admission``
    #: contract; these knobs only tune the worker.
    admission_recover_enabled: bool = Field(
        True, validation_alias="JOBS_ADMISSION_RECOVER_ENABLED"
    )
    admission_recover_interval_seconds: int = Field(
        15, ge=1, validation_alias="JOBS_ADMISSION_RECOVER_INTERVAL_SECONDS"
    )
    #: An attempt older than this is expired even when the Celery result backend
    #: still reports nothing about it. Keep it above the task budget so a
    #: legitimate long unit is not expired while it is still running.
    admission_attempt_timeout_seconds: int = Field(
        7800, ge=1, validation_alias="JOBS_ADMISSION_ATTEMPT_TIMEOUT_SECONDS"
    )
    #: Running attempts examined per recovery sweep.
    admission_pending_batch: int = Field(
        500, ge=1, validation_alias="JOBS_ADMISSION_PENDING_BATCH"
    )
    #: Ready units woken per recovery sweep.
    admission_ready_batch: int = Field(
        200, ge=1, validation_alias="JOBS_ADMISSION_READY_BATCH"
    )
    #: Active units examined per recovery sweep (the re-arm rescan).
    admission_scan_units: int = Field(
        1000, ge=1, validation_alias="JOBS_ADMISSION_SCAN_UNITS"
    )
    #: TTL of the recovery heartbeat key; producers read it to decide whether
    #: the worker side of the admission layer is alive.
    admission_heartbeat_ttl_seconds: int = Field(
        60, ge=1, validation_alias="JOBS_ADMISSION_HEARTBEAT_TTL_SECONDS"
    )

    # ------------------------------------------------------ flush conversation
    #: Fallback write sweep taken over from the API's ``flush-conversation``
    #: beat entry. Each run enumerates conversations whose sliding window never
    #: filled and admits their pending graph writes through the dispatch
    #: admission; the admitted units still run on the API's write worker.
    flush_conversation_enabled: bool = Field(
        True, validation_alias="JOBS_FLUSH_CONVERSATION_ENABLED"
    )
    flush_conversation_interval_seconds: int = Field(
        60, ge=1, validation_alias="JOBS_FLUSH_CONVERSATION_INTERVAL_SECONDS"
    )
    #: A backlog sweep is superseded by the next one, so it may be dropped.
    #: Must stay >= 1: ``expires=0`` would drop every beat message immediately
    #: and silently disable the sweep.
    flush_conversation_expires_seconds: int = Field(
        120, ge=1, validation_alias="JOBS_FLUSH_CONVERSATION_EXPIRES_SECONDS"
    )
    #: Community free-plan write QPS, applied when memory-enterprise is absent
    #: or returns no subscription. Keeps the API's ``default_free_plan`` value.
    quota_pre_user_memory_write_qps_limit: int = Field(
        50, ge=0, validation_alias="QUOTA_PRE_USER_MEMORY_WRITE_QPS_LIMIT"
    )

    # --------------------------------------------------------- storage outbox
    #: Take over the API's storage-outbox projection loop (the ``scan-outbox-
    #: projection`` and ``cleanup-outbox`` beat entries). The consumer side runs
    #: here, so it is on by default; the remaining knobs reuse the API's exact
    #: env names so the existing deployment config needs no rename.
    outbox_projection_enabled: bool = Field(
        True, validation_alias="JOBS_OUTBOX_PROJECTION_ENABLED"
    )
    #: Beat interval of one projection batch, in seconds. Also the entry's
    #: expiry: a backlog message is superseded by the next run.
    outbox_scan_interval_seconds: int = Field(
        5, ge=1, le=3600, validation_alias="OUTBOX_SCAN_INTERVAL_SECONDS"
    )
    #: Events claimed (and cleanup rows deleted) per batch/statement.
    outbox_batch_size: int = Field(
        100, ge=1, le=1000, validation_alias="OUTBOX_BATCH_SIZE"
    )
    #: Lease lifetime: a row whose heartbeat is older than this is reclaimable.
    #: The heartbeat renewal cadence is derived from it (``min(10, timeout/3)``).
    outbox_processing_timeout_seconds: int = Field(
        300, ge=30, le=3600, validation_alias="OUTBOX_PROCESSING_TIMEOUT_SECONDS"
    )
    #: Days a ``processed`` row is kept; mirrors the API's history window.
    outbox_retention_days: int = Field(
        30, ge=1, le=3650, validation_alias="OUTBOX_RETENTION_DAYS"
    )
    #: Days a ``failed`` row is kept: longer, because it is the only trace of a
    #: projection that never landed.
    outbox_failed_retention_days: int = Field(
        60, ge=1, le=3650, validation_alias="OUTBOX_FAILED_RETENTION_DAYS"
    )
    #: UTC hour of the daily retention cleanup (18 UTC matches the API, i.e.
    #: 02:00 Beijing time).
    outbox_cleanup_hour: int = Field(
        18, ge=0, le=23, validation_alias="OUTBOX_CLEANUP_HOUR"
    )
    #: Round-trips one cleanup run may make. Each round-trip deletes at most
    #: ``outbox_batch_size`` processed and as many failed rows, so one run removes
    #: at most ``2 × batch_size × iterations`` rows. Raise it to drain a backlog
    #: faster. The run also stops on its wall-clock budget
    #: (``MAX_CLEANUP_SECONDS``), which sits below the task's soft time limit, so
    #: the remaining rows simply keep for the next run.
    outbox_cleanup_max_iterations: int = Field(
        500, ge=1, le=10000, validation_alias="OUTBOX_CLEANUP_MAX_ITERATIONS"
    )
    #: Longest error text persisted on a failed row; kept bounded so a driver
    #: message cannot bloat the event row or the logs.
    outbox_error_max_length: int = Field(
        4096, ge=64, le=16384, validation_alias="OUTBOX_ERROR_MAX_LENGTH"
    )

    # ------------------------------------------------------------ Elasticsearch
    elasticsearch_host: str = Field(
        "https://127.0.0.1", validation_alias="ELASTICSEARCH_HOST"
    )
    elasticsearch_port: int = Field(
        9200, ge=1, le=65535, validation_alias="ELASTICSEARCH_PORT"
    )
    elasticsearch_username: str = Field("elastic", validation_alias="ELASTICSEARCH_USERNAME")
    elasticsearch_password: str = Field("", validation_alias="ELASTICSEARCH_PASSWORD")
    elasticsearch_verify_certs: bool = Field(
        False, validation_alias="ELASTICSEARCH_VERIFY_CERTS"
    )
    elasticsearch_ca_certs: str = Field("", validation_alias="ELASTICSEARCH_CA_CERTS")
    elasticsearch_request_timeout_seconds: float = Field(
        120.0, gt=0, validation_alias="ELASTICSEARCH_REQUEST_TIMEOUT"
    )
    elasticsearch_retry_on_timeout: bool = Field(
        True, validation_alias="ELASTICSEARCH_RETRY_ON_TIMEOUT"
    )
    elasticsearch_max_retries: int = Field(
        10, ge=0, validation_alias="ELASTICSEARCH_MAX_RETRIES"
    )
    elasticsearch_connections_per_node: int = Field(
        20, ge=1, validation_alias="JOBS_ELASTICSEARCH_CONNECTIONS_PER_NODE"
    )

    # Only deployments with a scope provider enable the periodic recovery sweep.
    field_backfill_enabled: bool = Field(False, validation_alias="JOBS_FIELD_BACKFILL_ENABLED")
    backfill_global_limit: int = Field(
        100, ge=1, le=1000, validation_alias="JOBS_FIELD_BACKFILL_GLOBAL_LIMIT"
    )
    backfill_workspace_limit: int = Field(
        20, ge=1, le=200, validation_alias="JOBS_FIELD_BACKFILL_WORKSPACE_LIMIT"
    )
    # At 5s per message the last unit must still fit inside its 150s lease.
    backfill_dispatch_batch: int = Field(
        20, ge=1, le=20, validation_alias="JOBS_FIELD_BACKFILL_DISPATCH_BATCH"
    )
    backfill_blocked_timeout_seconds: int = Field(
        1800, ge=60, validation_alias="JOBS_FIELD_BACKFILL_BLOCKED_TIMEOUT_SECONDS"
    )

    # ------------------------------------------------------- enterprise service
    #: Optional memory-enterprise service. Empty means the open build: enterprise
    #: tables (ontology scene names, ...) are simply unavailable and the fields
    #: that depend on them are skipped. The service owns those tables and their
    #: migrations, so this worker never touches an enterprise schema directly.
    memory_enterprise_base_url: str = Field(
        "", validation_alias="MEMORY_ENTERPRISE_BASE_URL"
    )
    memory_enterprise_timeout_seconds: float = Field(
        3.0, gt=0, validation_alias="MEMORY_ENTERPRISE_TIMEOUT_SECONDS"
    )
    #: Extraction alerts are best-effort during a fast write; keep their HTTP
    #: call short so a wide Embedding outage cannot tie up worker threads.
    memory_enterprise_alert_timeout_seconds: float = Field(
        1.0, gt=0, validation_alias="MEMORY_ENTERPRISE_ALERT_TIMEOUT_SECONDS"
    )
    #: Shared service credential memory-enterprise checks as ``X-Internal-Token``.
    #: The same value is configured on memory-enterprise and memory-profile;
    #: missing leaves enterprise calls degraded as unavailable.
    memory_internal_token: SecretStr = Field(
        SecretStr(""), validation_alias="MEMORY_INTERNAL_TOKEN"
    )

    # ------------------------------------------------------- service-to-service
    # memory-enterprise calls authenticate with the static shared token above.
    # File-service URL lookups use its public read, so no token is sent.

    # --------------------------------------------------------------------- Neo4j
    neo4j_uri: str = Field("bolt://localhost:7687", validation_alias="NEO4J_URI")
    neo4j_username: str = Field(
        "neo4j", validation_alias=AliasChoices("NEO4J_USERNAME", "NEO4J_USER")
    )
    neo4j_password: str = Field("", validation_alias="NEO4J_PASSWORD")
    neo4j_database: str | None = Field(None, validation_alias="NEO4J_DATABASE")
    neo4j_max_pool_size: int = Field(30, ge=1, validation_alias="NEO4J_MAX_POOL_SIZE")
    neo4j_acquisition_timeout_seconds: float = Field(
        30.0, gt=0, validation_alias="NEO4J_ACQ_TIMEOUT"
    )
    neo4j_max_connection_lifetime_seconds: int = Field(
        3600, ge=0, validation_alias="NEO4J_MAX_CONN_LIFETIME"
    )
    neo4j_connection_timeout_seconds: float = Field(
        30.0, gt=0, validation_alias="NEO4J_CONN_TIMEOUT"
    )

    @field_validator("log_level", mode="before")
    @classmethod
    def normalize_log_level(cls, value: object) -> object:
        return value.upper() if isinstance(value, str) else value

    @field_validator("elasticsearch_host")
    @classmethod
    def validate_elasticsearch_host(cls, value: str) -> str:
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise ValueError("ELASTICSEARCH_HOST must be an absolute HTTP(S) URL")
        return value

    @field_validator("memory_enterprise_base_url")
    @classmethod
    def validate_memory_enterprise_base_url(cls, value: str) -> str:
        if not value:
            return value
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("MEMORY_ENTERPRISE_BASE_URL must be an absolute HTTP(S) URL")
        return value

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
    def validate_model_service_grpc(self) -> JobsSettings:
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

    @field_validator(
        "extract_pruning_request_timeout_seconds",
        "statement_classifier_timeout_seconds",
        "preference_gate_timeout_seconds",
        mode="before",
    )
    @classmethod
    def _clamp_http_timeout(cls, value: object) -> float:
        """API parity: ``max(0.1, float(env))``."""

        return max(0.1, float(value))

    @field_validator("file_service_base_url")
    @classmethod
    def _validate_file_service_base_url(cls, value: str) -> str:
        if not value:
            return value
        parsed = urlparse(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            raise ValueError("FILE_SERVICE_BASE_URL must be an absolute HTTP(S) URL")
        if parsed.query or parsed.fragment:
            raise ValueError(
                "FILE_SERVICE_BASE_URL must not contain query or fragment"
            )
        return value

    @property
    def sync_database_url(self) -> str:
        """SQLAlchemy URL for the blocking psycopg driver."""

        if self.database_url:
            return _as_sync_postgres_url(self.database_url)
        user = quote_plus(self.database_user)
        password = quote_plus(self.database_password)
        auth = f"{user}:{password}" if self.database_password else user
        return (
            f"postgresql+psycopg://{auth}@{self.database_host}:"
            f"{self.database_port}/{self.database_name}"
        )

    def get_memory_output_path(self, filename: str = "") -> str:
        """Full path for one memory-module debug output file."""
        base_path = Path(self.memory_output_dir)
        if filename:
            return str(base_path / filename)
        return str(base_path)

    def ensure_memory_output_dir(self) -> None:
        """Create the memory-module output directory when missing."""
        Path(self.memory_output_dir).mkdir(parents=True, exist_ok=True)

    @property
    def resolved_redis_url(self) -> str:
        """Redis URL used for business data (not the Celery broker/backend)."""

        if self.redis_url:
            return self.redis_url
        password = f":{quote_plus(self.redis_password)}@" if self.redis_password else ""
        return f"redis://{password}{self.redis_host}:{self.redis_port}/{self.redis_db}"

    @property
    def resolved_celery_broker_url(self) -> str:
        if self.celery_broker_url:
            return self.celery_broker_url
        return _redis_url_with_db(self.resolved_redis_url, self.redis_db_celery_broker)

    @property
    def resolved_celery_result_backend(self) -> str:
        if self.celery_result_backend:
            return self.celery_result_backend
        return _redis_url_with_db(self.resolved_redis_url, self.redis_db_celery_backend)

    @property
    def jobs_extension_module_names(self) -> tuple[str, ...]:
        """The configured extension modules, trimmed and de-duplicated."""

        names: list[str] = []
        for part in self.jobs_extension_modules.split(","):
            name = part.strip()
            if name and name not in names:
                names.append(name)
        return tuple(names)

    @property
    def elasticsearch_hosts(self) -> list[str]:
        host = self.elasticsearch_host.rstrip("/")
        parsed = urlparse(host)
        if parsed.port is not None:
            return [host]
        return [f"{host}:{self.elasticsearch_port}"]
