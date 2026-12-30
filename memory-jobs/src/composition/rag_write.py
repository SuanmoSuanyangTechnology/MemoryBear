"""RAG write domain wiring.

One use case around four adapters: the shared Elasticsearch client (idempotent
upsert), the PostgreSQL write-owner resolver (merge redirect + deleted-owner
detection), the ``memory_write`` fair lock and the model-service embedding
factory. Configuration is read at execution time through the existing
``PostgresMemoryConfigReader`` (the same reader the fast path uses), so a model
swap while a unit waits is honoured.

Every adapter holds only lazy client providers; nothing connects at build time.
"""

from __future__ import annotations

from dataclasses import dataclass
from uuid import UUID

from src.application.write.rag.rag_job import WriteRagMemoryPayloadUseCase
from src.application.write.rag.rag_write import WriteRagMemoryUseCase
from src.composition.shared import SharedDependencies
from src.domain.shared.ids import ModelConfigId, TenantId
from src.infrastructure.llm.embedding_factory import ModelServiceEmbeddingFactory
from src.infrastructure.llm.embedding_text_limits import truncate_for_embedding
from src.infrastructure.lock.memory_write_lock import MemoryWriteLockFactory
from src.infrastructure.persistence.elasticsearch.rag_store import (
    ElasticsearchRagStore,
)
from src.infrastructure.persistence.postgres.memory_config_reader import (
    PostgresMemoryConfigReader,
)
from src.infrastructure.persistence.postgres.write_owner_resolver import (
    PostgresWriteOwnerResolver,
)
from src.runtime import JobsRuntime


@dataclass(frozen=True, slots=True)
class RagWriteDependencies:
    """Everything the RAG write handler needs, already assembled."""

    write: WriteRagMemoryPayloadUseCase


class RagWriteWiring:
    """Build this domain's handler inputs from its dependencies."""

    def __init__(self, dependencies: RagWriteDependencies) -> None:
        self._dependencies = dependencies

    def write(self) -> WriteRagMemoryPayloadUseCase:
        return self._dependencies.write


def build_rag_write_dependencies(
    runtime: JobsRuntime, shared: SharedDependencies
) -> RagWriteDependencies:
    """Assemble the RAG write path from shared services and runtime clients."""

    del shared  # the RAG path shares no service with the generation domains
    session_factory = runtime.postgres.session_factory()
    embeddings = ModelServiceEmbeddingFactory(runtime.model_service)

    def embedder_factory(config_id: UUID, tenant_id: UUID):
        return embeddings.embedding_model(
            ModelConfigId(config_id), TenantId(tenant_id)
        )

    return RagWriteDependencies(
        write=WriteRagMemoryPayloadUseCase(
            write=WriteRagMemoryUseCase(
                ElasticsearchRagStore(lambda: runtime.elasticsearch.client())
            ),
            owner_resolver=PostgresWriteOwnerResolver(session_factory),
            embedder_factory=embedder_factory,
            truncate=truncate_for_embedding,
            lock_factory=MemoryWriteLockFactory(lambda: runtime.redis.client()),
            config_reader=PostgresMemoryConfigReader(session_factory),
        )
    )


def build_rag_write_wiring(
    runtime: JobsRuntime, shared: SharedDependencies
) -> RagWriteWiring:
    """Pure assembly for the container (registry expects the wiring)."""

    return RagWriteWiring(build_rag_write_dependencies(runtime, shared))


__all__ = [
    "RagWriteDependencies",
    "RagWriteWiring",
    "build_rag_write_dependencies",
    "build_rag_write_wiring",
]