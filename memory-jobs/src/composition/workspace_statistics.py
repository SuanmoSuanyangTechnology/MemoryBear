"""Assemble the two workspace snapshot jobs without opening network connections."""

from src.application.workspace_statistics import WorkspaceStatistics
from src.composition.shared import SharedDependencies
from src.infrastructure.cache.workspace_statistics import RedisSnapshotStore
from src.infrastructure.lock.background_reservation import RedisBackgroundReservation
from src.infrastructure.memory_enterprise_workspace_statistics import (
    MemoryEnterpriseWorkspaceSceneNames,
)
from src.infrastructure.persistence.neo4j.workspace_statistics import Neo4jWorkspaceStatistics
from src.infrastructure.persistence.postgres.workspace_statistics import (
    PostgresWorkspaceStatisticsReader,
)
from src.infrastructure.workspace_statistics_graph import WorkspaceGraphStatistics
from src.runtime import JobsRuntime


def build_workspace_statistics_wiring(
    runtime: JobsRuntime, shared: SharedDependencies
) -> WorkspaceStatistics:
    return WorkspaceStatistics(
        reader=PostgresWorkspaceStatisticsReader(runtime.postgres),
        graph=WorkspaceGraphStatistics(
            runtime.elasticsearch,
            Neo4jWorkspaceStatistics(runtime.neo4j),
            shared.settings.memory_read_backend,
        ),
        reservation=RedisBackgroundReservation(
            runtime.result_backend_redis, "workspace_statistics:inflight", 12 * 3600
        ),
        store=RedisSnapshotStore(runtime.redis),
        publish=shared.publisher.publish_workspace_snapshot,
        scene_names=MemoryEnterpriseWorkspaceSceneNames(runtime.memory_enterprise),
    )
