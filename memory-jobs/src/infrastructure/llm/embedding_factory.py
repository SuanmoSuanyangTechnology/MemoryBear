"""Adapt the model service manager to the application's embedding-model port."""

from __future__ import annotations

from src.application.ports.shared.embedding_model import EmbeddingModel
from src.application.ports.shared.embedding_model_factory import EmbeddingModelFactory
from src.domain.shared.ids import ModelConfigId, TenantId
from src.infrastructure.model_service import ModelServiceManager


class _BlockingEmbedding:
    """The langchain ``Embeddings`` shape over the shared invoke seam."""

    def __init__(
        self,
        manager: ModelServiceManager,
        config_id: ModelConfigId,
        tenant_id: TenantId,
        timeout_seconds: float | None,
    ) -> None:
        self._manager = manager
        self._config_id = config_id
        self._tenant_id = tenant_id
        self._timeout = timeout_seconds

    def embed_documents(self, texts: list[str]) -> list[list[float]]:
        return self._manager.embed_texts(
            self._config_id.value,
            self._tenant_id.value,
            list(texts),
            timeout_seconds=self._timeout,
        )

    def embed_query(self, text: str) -> list[float]:
        vectors = self.embed_documents([text])
        return vectors[0] if vectors else []


class ModelServiceEmbeddingFactory(EmbeddingModelFactory):
    """Turn a resolved configuration into a blocking embedding model."""

    def __init__(self, manager: ModelServiceManager) -> None:
        self._manager = manager

    def embedding_model(
        self,
        config_id: ModelConfigId,
        tenant_id: TenantId,
        *,
        timeout_seconds: float | None = None,
    ) -> EmbeddingModel:
        return _BlockingEmbedding(self._manager, config_id, tenant_id, timeout_seconds)


__all__ = ["ModelServiceEmbeddingFactory"]