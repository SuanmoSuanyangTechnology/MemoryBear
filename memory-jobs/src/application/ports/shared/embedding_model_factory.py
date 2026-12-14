"""Embedding-model factory port.

The embedding twin of :mod:`src.application.ports.shared.chat_model_factory`: the
application names a configuration and a tenant and the factory returns a callable
model. The infrastructure adapter builds it over the model-service invoke seam,
so no caller ever sees a provider credential.
"""

from __future__ import annotations

from typing import Protocol

from src.application.ports.shared.embedding_model import EmbeddingModel
from src.domain.shared.ids import ModelConfigId, TenantId


class EmbeddingModelFactory(Protocol):
    def embedding_model(
        self,
        config_id: ModelConfigId,
        tenant_id: TenantId,
        *,
        timeout_seconds: float | None = None,
    ) -> EmbeddingModel: ...


__all__ = ["EmbeddingModelFactory"]
