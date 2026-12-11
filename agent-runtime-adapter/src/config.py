"""Validated configuration contracts for the agent runtime adapter."""

from __future__ import annotations

from typing import Any, Literal
from urllib.parse import quote_plus

from pydantic import Field, SecretStr, field_validator, model_validator
from pydantic_settings import BaseSettings, PydanticBaseSettingsSource, SettingsConfigDict


class AgentRuntimeSettings(BaseSettings):
    """Immutable settings constructed only from the bootstrap merge."""

    model_config = SettingsConfigDict(
        case_sensitive=False,
        extra="ignore",
        frozen=True,
        populate_by_name=True,
    )

    service_name: Literal["agent-runtime-adapter"] = "agent-runtime-adapter"

    # Shared environment variables (same names as the other split services)
    deployment_mode: str = Field(default="community", validation_alias="DEPLOYMENT_MODE")
    environment: str = Field(default="development", validation_alias="ENVIRONMENT")
    i18n_default_language: str = Field(default="zh", validation_alias="I18N_DEFAULT_LANGUAGE")
    db_host: str = Field(default="127.0.0.1", validation_alias="DB_HOST")
    db_port: int = Field(default=5432, ge=1, le=65535, validation_alias="DB_PORT")
    db_user: str = Field(default="postgres", validation_alias="DB_USER")
    db_password: SecretStr = Field(default=SecretStr("password"), validation_alias="DB_PASSWORD")
    db_name: str = Field(default="redbear-mem", validation_alias="DB_NAME")

    # Adapter environment variables
    agent_runtime_host: str = Field(default="0.0.0.0", validation_alias="AGENT_RUNTIME_HOST")
    agent_runtime_port: int = Field(
        default=8091,
        ge=1,
        le=65535,
        validation_alias="AGENT_RUNTIME_PORT",
    )
    agent_runtime_log_level: str = Field(
        default="INFO",
        validation_alias="AGENT_RUNTIME_LOG_LEVEL",
    )
    agent_runtime_log_format: str = Field(
        default="text",
        validation_alias="AGENT_RUNTIME_LOG_FORMAT",
    )
    agent_runtime_db_pool_size: int = Field(
        default=10,
        ge=1,
        validation_alias="AGENT_RUNTIME_DB_POOL_SIZE",
    )
    agent_runtime_db_max_overflow: int = Field(
        default=5,
        ge=0,
        validation_alias="AGENT_RUNTIME_DB_MAX_OVERFLOW",
    )
    agent_runtime_db_pool_recycle: int = Field(
        default=1800,
        ge=1,
        validation_alias="AGENT_RUNTIME_DB_POOL_RECYCLE",
    )
    agent_runtime_db_pool_timeout: int = Field(
        default=30,
        ge=1,
        validation_alias="AGENT_RUNTIME_DB_POOL_TIMEOUT",
    )
    agent_runtime_db_pool_pre_ping: bool = Field(
        default=True,
        validation_alias="AGENT_RUNTIME_DB_POOL_PRE_PING",
    )
    agent_runtime_db_statement_timeout_ms: int = Field(
        default=60000,
        ge=1,
        validation_alias="AGENT_RUNTIME_DB_STATEMENT_TIMEOUT_MS",
    )
    agent_runtime_health_probe_timeout_seconds: float = Field(
        default=3.0,
        gt=0,
        validation_alias="AGENT_RUNTIME_HEALTH_PROBE_TIMEOUT_SECONDS",
    )

    # Internal-plane auth: direct trusts upstream identity headers (NetworkPolicy
    # boundary); gateway verifies the internal RS256 token via JWKS.
    agent_runtime_auth_mode: Literal["direct", "gateway"] = Field(
        default="direct",
        validation_alias="AGENT_RUNTIME_AUTH_MODE",
    )
    agent_runtime_jwks_url: str | None = Field(
        default=None,
        validation_alias="AGENT_RUNTIME_JWKS_URL",
    )
    agent_runtime_internal_aud: str = Field(
        default="agent-runtime",
        validation_alias="AGENT_RUNTIME_INTERNAL_AUD",
    )

    # Upstream engine (dsh-remote-runtime control plane)
    agent_runtime_cp_base_url: str = Field(
        default="http://127.0.0.1:18080",
        validation_alias="AGENT_RUNTIME_CP_BASE_URL",
    )
    agent_runtime_cp_timeout_s: float = Field(
        default=30.0,
        gt=0,
        validation_alias="AGENT_RUNTIME_CP_TIMEOUT_S",
    )
    agent_runtime_cp_connect_timeout_s: float = Field(
        default=5.0,
        gt=0,
        validation_alias="AGENT_RUNTIME_CP_CONNECT_TIMEOUT_S",
    )

    # Model service (invoke contract owner) and the facade URL handed to the
    # engine. The facade URL must be reachable from the sandbox.
    agent_runtime_model_service_base_url: str = Field(
        default="http://127.0.0.1:8080",
        validation_alias="AGENT_RUNTIME_MODEL_SERVICE_BASE_URL",
    )
    agent_runtime_model_service_timeout_s: float = Field(
        default=300.0,
        gt=0,
        validation_alias="AGENT_RUNTIME_MODEL_SERVICE_TIMEOUT_S",
    )
    agent_runtime_model_service_connect_timeout_s: float = Field(
        default=5.0,
        gt=0,
        validation_alias="AGENT_RUNTIME_MODEL_SERVICE_CONNECT_TIMEOUT_S",
    )
    agent_runtime_facade_base_url: str = Field(
        default="http://127.0.0.1:8091/internal/v1/model",
        validation_alias="AGENT_RUNTIME_FACADE_BASE_URL",
    )

    # Session-scoped model token (HMAC). Required outside development.
    agent_runtime_model_token_secret: SecretStr = Field(
        default=SecretStr(""),
        validation_alias="AGENT_RUNTIME_MODEL_TOKEN_SECRET",
    )
    agent_runtime_model_token_ttl_s: int = Field(
        default=86400,
        ge=60,
        validation_alias="AGENT_RUNTIME_MODEL_TOKEN_TTL_S",
    )
    agent_runtime_model_token_refresh_margin_s: int = Field(
        default=1800,
        ge=0,
        validation_alias="AGENT_RUNTIME_MODEL_TOKEN_REFRESH_MARGIN_S",
    )
    agent_runtime_max_steps: int = Field(
        default=50,
        ge=1,
        validation_alias="AGENT_RUNTIME_MAX_STEPS",
    )
    agent_runtime_input_modalities: str = Field(
        default="text,image",
        validation_alias="AGENT_RUNTIME_INPUT_MODALITIES",
    )
    agent_runtime_dev_ui_enabled: bool = Field(
        default=False,
        validation_alias="AGENT_RUNTIME_DEV_UI_ENABLED",
    )

    # Application service (dsh_agent bundle + resource proxy owner). Called in
    # direct mode with the same X-App-* identity headers the gateway injects.
    agent_runtime_app_service_base_url: str = Field(
        default="http://127.0.0.1:8010",
        validation_alias="AGENT_RUNTIME_APP_SERVICE_BASE_URL",
    )
    agent_runtime_app_service_timeout_s: float = Field(
        default=30.0,
        gt=0,
        validation_alias="AGENT_RUNTIME_APP_SERVICE_TIMEOUT_S",
    )
    agent_runtime_app_service_connect_timeout_s: float = Field(
        default=5.0,
        gt=0,
        validation_alias="AGENT_RUNTIME_APP_SERVICE_CONNECT_TIMEOUT_S",
    )

    # MCP resource bridge URL handed to the engine/worker. Must be reachable
    # from the sandbox (host.docker.internal on Docker Desktop, service DNS in
    # k8s), so it is deliberately separate from the adapter's own bind address.
    agent_runtime_mcp_bridge_base_url: str = Field(
        default="http://127.0.0.1:8091/internal/v1/agent-runtime/mcp",
        validation_alias="AGENT_RUNTIME_MCP_BRIDGE_BASE_URL",
    )
    agent_runtime_builder_max_steps: int = Field(
        default=80,
        ge=1,
        validation_alias="AGENT_RUNTIME_BUILDER_MAX_STEPS",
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

    @field_validator("agent_runtime_log_level")
    @classmethod
    def normalize_log_level(cls, value: str) -> str:
        normalized = value.upper()
        if normalized not in {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}:
            raise ValueError("AGENT_RUNTIME_LOG_LEVEL is invalid")
        return normalized

    @model_validator(mode="after")
    def check_model_token_secret(self) -> AgentRuntimeSettings:
        if (
            self.environment != "development"
            and not self.agent_runtime_model_token_secret.get_secret_value()
        ):
            raise ValueError(
                "AGENT_RUNTIME_MODEL_TOKEN_SECRET is required outside development"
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

    @property
    def input_modalities(self) -> list[str]:
        return [
            part.strip()
            for part in self.agent_runtime_input_modalities.split(",")
            if part.strip()
        ]

    def safe_summary(self) -> dict[str, Any]:
        """Return only non-sensitive startup metadata."""

        return {
            "service": self.service_name,
            "deployment_mode": self.deployment_mode,
            "host": self.agent_runtime_host,
            "port": self.agent_runtime_port,
            "auth_mode": self.agent_runtime_auth_mode,
            "cp_base_url": self.agent_runtime_cp_base_url,
            "model_service_base_url": self.agent_runtime_model_service_base_url,
            "db_host": self.db_host,
            "db_port": self.db_port,
        }


_configured_settings: AgentRuntimeSettings | None = None


def configure_settings(settings: AgentRuntimeSettings) -> None:
    """Record the process-level settings assembled during app construction."""

    global _configured_settings
    _configured_settings = settings


def current_settings() -> AgentRuntimeSettings:
    """Return the active settings; build from the environment when unset."""

    if _configured_settings is not None:
        return _configured_settings
    from .bootstrap import get_settings

    return get_settings()
