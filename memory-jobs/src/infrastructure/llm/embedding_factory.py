"""Adapt the model service manager to the application's embedding-model port."""

from __future__ import annotations

from src.application.ports.shared.embedding_model import EmbeddingModel
from src.application.ports.shared.embedding_model_factory import EmbeddingModelFactory
from src.domain.shared.ids import ModelConfigId, TenantId
from src.infrastructure.model_service import ModelServiceManager


class ModelServiceEmbeddingFactory(EmbeddingModelFactory):
    """Turn a resolved configuration into a blocking embedding model.

    Mirrors ``ModelServiceChatModelFactory`` by explicitly inheriting the
    protocol. The returned object is the manager's ``LimitedEmbeddingModel``,
    which owns the document cap — this factory is only the port seam.
    """

    def __init__(self, manager: ModelServiceManager) -> None:
        self._manager = manager

    def embedding_model(
        self,
        config_id: ModelConfigId,
        tenant_id: TenantId,
        *,
        timeout_seconds: float | None = None,
    ) -> EmbeddingModel:
        return self._manager.embedding_model(
            config_id.value,
            tenant_id.value,
            timeout_seconds=timeout_seconds,
        )


__all__ = ["ModelServiceEmbeddingFactory"]
