"""Lazy GDS wiring.

Inflight reservations and write locks use separate Redis clients (result-backend
and business respectively); PostgreSQL and Neo4j provide storage.
"""

from __future__ import annotations

from dataclasses import dataclass

from src.application.gds_topology import ComputeGdsTopologyUseCase, ScanGdsTopologyUseCase
from src.application.outbox.enqueue import EnqueueOutboxEventsUseCase
from src.composition.shared import SharedDependencies
from src.config import JobsSettings
from src.infrastructure.lock.gds_topology import RedisGdsCoordinationProvider
from src.infrastructure.persistence.neo4j.gds_topology import Neo4jGdsGraphProvider
from src.infrastructure.persistence.postgres.gds_topology_repository import (
    PostgresGdsCandidateReader,
)
from src.infrastructure.persistence.postgres.memory_value_event_writer import (
    PostgresMemoryValueEventWriter,
)
from src.infrastructure.persistence.postgres.outbox_writer import PostgresOutboxWriter
from src.runtime import JobsRuntime


@dataclass(frozen=True, slots=True)
class GdsTopologyWiring:
    settings: JobsSettings
    shared: SharedDependencies
    coordination: RedisGdsCoordinationProvider
    candidates: PostgresGdsCandidateReader
    graphs: Neo4jGdsGraphProvider
    outbox: EnqueueOutboxEventsUseCase
    display: PostgresMemoryValueEventWriter

    def scan(self) -> ScanGdsTopologyUseCase:
        return ScanGdsTopologyUseCase(
            candidates=self.candidates,
            coordination=self.coordination,
            publisher=self.shared.publisher,
            active_hours=self.settings.gds_topology_active_hours,
            inflight_ttl=self.settings.gds_topology_inflight_ttl_sec,
        )

    def compute(self) -> ComputeGdsTopologyUseCase:
        return ComputeGdsTopologyUseCase(
            coordination=self.coordination,
            graphs=self.graphs,
            outbox=self.outbox,
            display=self.display,
        )


def build_gds_topology_wiring(
    runtime: JobsRuntime, shared: SharedDependencies
) -> GdsTopologyWiring:
    sessions = runtime.postgres.session_factory()
    return GdsTopologyWiring(
        settings=shared.settings,
        shared=shared,
        coordination=RedisGdsCoordinationProvider(runtime.result_backend_redis, runtime.redis),
        candidates=PostgresGdsCandidateReader(sessions),
        graphs=Neo4jGdsGraphProvider(runtime.neo4j),
        outbox=EnqueueOutboxEventsUseCase(PostgresOutboxWriter(sessions)),
        display=PostgresMemoryValueEventWriter(sessions),
    )
