"""Assemble daily and on-demand workspace memory snapshots."""

from src.application.memory_increment import WriteAllWorkspacesMemory, WriteTotalMemory
from src.composition.shared import SharedDependencies
from src.infrastructure.persistence.elasticsearch.rag_memory_counts import RagMemoryCounts
from src.infrastructure.persistence.postgres.memory_increment_repository import (
    PostgresMemoryIncrementRepository,
)
from src.runtime import JobsRuntime


def build_write_total_memory_wiring(
    runtime: JobsRuntime, shared: SharedDependencies
) -> WriteTotalMemory:
    return WriteTotalMemory(
        PostgresMemoryIncrementRepository(runtime.postgres.session_factory()),
        RagMemoryCounts(runtime.elasticsearch).by_user,
    )


def build_memory_increment_wiring(
    runtime: JobsRuntime, shared: SharedDependencies
) -> WriteAllWorkspacesMemory:
    return WriteAllWorkspacesMemory(
        PostgresMemoryIncrementRepository(runtime.postgres.session_factory())
    )
