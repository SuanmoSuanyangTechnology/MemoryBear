"""Lifecycle boundary for the shared RedBear model client pool."""

from __future__ import annotations

from typing import TYPE_CHECKING

from redbear_model import ModelRuntimeOptions
from redbear_model.runtime.client_pool import ModelClientPool

from ..config import ModelServiceSettings

if TYPE_CHECKING:
    from ..services.platform_inference import PlatformInference


class ModelRuntimeManager:
    """Lazily own model HTTP clients without resolving model credentials."""

    def __init__(self, settings: ModelServiceSettings) -> None:
        self._settings = settings
        self._platform: PlatformInference | None = None
        self._pool: ModelClientPool | None = None

    @property
    def platform(self) -> PlatformInference:
        if self._platform is None:
            from ..services.platform_inference import PlatformInference

            self._platform = PlatformInference(self._settings)
        return self._platform

    @platform.setter
    def platform(self, value: PlatformInference | None) -> None:
        self._platform = value

    @property
    def initialized(self) -> bool:
        return self._pool is not None

    @property
    def pool(self) -> ModelClientPool:
        if self._pool is None:
            self._pool = ModelClientPool(
                ModelRuntimeOptions(
                    timeout_s=self._settings.llm_timeout,
                    max_retries=self._settings.llm_max_retries,
                    concurrency=self._settings.model_concurrency,
                    custom_private_targets=self._settings.model_custom_private_targets,
                    http_max_connections=self._settings.model_http_max_connections,
                    http_max_keepalive_connections=(
                        self._settings.model_http_max_keepalive_connections
                    ),
                    http_trust_env=self._settings.model_http_trust_env,
                    bedrock_max_pool_connections=(
                        self._settings.bedrock_max_pool_connections
                    ),
                    bedrock_max_retries=self._settings.bedrock_max_retries,
                    embedding_batch_size=self._settings.embedding_batch_size,
                )
            )
        return self._pool

    async def aclose(self) -> None:
        platform, pool = self._platform, self._pool
        self.platform = self._pool = None
        try:
            if platform is not None:
                await platform.aclose()
        finally:
            if pool is not None:
                await pool.aclose()

    def reset_after_fork(self) -> None:
        self.platform = None
        self._pool = None
