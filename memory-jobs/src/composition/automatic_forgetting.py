"""Wire scheduled forgetting to quota, lock, graph and audit adapters."""

from src.application.forgetting.automatic import AutomaticForgettingUseCases
from src.application.outbox.enqueue import EnqueueOutboxEventsUseCase
from src.composition.shared import SharedDependencies
from src.infrastructure.automatic_forgetting_quota import TenantAutomaticForgettingQuota
from src.infrastructure.lock.automatic_forgetting import RedisAutomaticForgetting
from src.infrastructure.persistence.neo4j.automatic_forgetting import Neo4jAutomaticForgetting
from src.infrastructure.persistence.postgres.automatic_forgetting_repository import (
    PostgresAutomaticForgetting,
)
from src.infrastructure.persistence.postgres.outbox_writer import PostgresOutboxWriter
from src.runtime import JobsRuntime


def build_automatic_forgetting_wiring(
    runtime: JobsRuntime, shared: SharedDependencies
) -> AutomaticForgettingUseCases:
    sessions = runtime.postgres.session_factory()
    return AutomaticForgettingUseCases(
        graph=Neo4jAutomaticForgetting(runtime.neo4j),
        repository=PostgresAutomaticForgetting(sessions),
        coordination=RedisAutomaticForgetting(runtime.redis, runtime.result_backend_redis),
        quota=TenantAutomaticForgettingQuota(
            runtime.memory_enterprise, shared.settings.free_end_user_memory_limit, runtime.redis
        ),
        publisher=shared.publisher,
        outbox=EnqueueOutboxEventsUseCase(PostgresOutboxWriter(sessions)),
        cache=shared.task_cache,
    )
