"""Assemble the daily workspace memory snapshot job."""

from src.application.memory_increment import WriteAllWorkspacesMemory
from src.composition.shared import SharedDependencies
from src.infrastructure.persistence.postgres.memory_increment_repository import (
    PostgresMemoryIncrementRepository,
)
from src.runtime import JobsRuntime


def build_memory_increment_wiring(
    runtime: JobsRuntime, shared: SharedDependencies
) -> WriteAllWorkspacesMemory:
    return WriteAllWorkspacesMemory(
        PostgresMemoryIncrementRepository(runtime.postgres.session_factory())
    )
