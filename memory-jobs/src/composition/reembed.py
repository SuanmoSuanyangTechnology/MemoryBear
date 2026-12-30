"""Re-embed task wiring: Postgres state, Redis coordination, vector stores."""

from __future__ import annotations

from src.application.reembed.service import ReembedService
from src.composition.shared import SharedDependencies
from src.infrastructure.cache.reembed_degrade import RedisReembedDegradeCache
from src.infrastructure.cache.reembed_state import RedisReembedStateStore
from src.infrastructure.llm.embedding_factory import ModelServiceEmbeddingFactory
from src.infrastructure.memory_enterprise_reembed_alerts import (
    build_reembed_alert_reporter,
)
from src.infrastructure.persistence.elasticsearch.reembed_rag import (
    ElasticsearchRagReembedStore,
)
from src.infrastructure.persistence.neo4j.reembed_nodes import Neo4jReembedNodeStore
from src.infrastructure.persistence.postgres.outbox_writer import PostgresOutboxWriter
from src.infrastructure.persistence.postgres.reembed_repository import (
    PostgresReembedJobStore,
)
from src.runtime import JobsRuntime


class ReembedWiring:
    """Expose the shared re-embed service to the inbound job handlers."""

    def __init__(self, service: ReembedService) -> None:
        self._service = service

    def run_job(self) -> ReembedService:
        return self._service

    def process_end_user(self) -> ReembedService:
        return self._service

    def reconcile(self) -> ReembedService:
        return self._service


def build_reembed_wiring(
    runtime: JobsRuntime, shared: SharedDependencies
) -> ReembedWiring:
    session_factory = runtime.postgres.session_factory()
    service = ReembedService(
        job_store=PostgresReembedJobStore(session_factory),
        state=RedisReembedStateStore(runtime.redis.client),
        degrade_cache=RedisReembedDegradeCache(runtime.redis.client),
        embedder_factory=ModelServiceEmbeddingFactory(runtime.model_service),
        node_store=Neo4jReembedNodeStore(
            runtime.neo4j, PostgresOutboxWriter(session_factory)
        ),
        rag_store=ElasticsearchRagReembedStore(runtime.elasticsearch),
        alerts=build_reembed_alert_reporter(runtime.memory_enterprise),
        publisher=shared.publisher,
        embedding_batch_size=shared.settings.embedding_batch_size,
    )
    return ReembedWiring(service)


__all__ = ["ReembedWiring", "build_reembed_wiring"]
