"""Assemble the draft end-user cleanup use cases."""

from src.application.draft_data.clean import DraftDataCleanUseCases
from src.composition.shared import SharedDependencies
from src.infrastructure.lock.draft_data import RedisDraftDataCoordination
from src.infrastructure.persistence.neo4j.draft_data_clean import (
    Neo4jDraftDataGraphCleaner,
)
from src.infrastructure.persistence.postgres.draft_data_repository import (
    PostgresDraftDataRepository,
)
from src.infrastructure.persistence.postgres.outbox_writer import PostgresOutboxWriter
from src.runtime import JobsRuntime


def build_draft_data_wiring(
    runtime: JobsRuntime, shared: SharedDependencies
) -> DraftDataCleanUseCases:
    sessions = runtime.postgres.session_factory()
    return DraftDataCleanUseCases(
        repository=PostgresDraftDataRepository(sessions),
        graph=Neo4jDraftDataGraphCleaner(
            runtime.neo4j, PostgresOutboxWriter(sessions)
        ),
        coordination=RedisDraftDataCoordination(runtime.redis),
        publisher=shared.publisher,
        page_size=shared.settings.scan_page_size,
    )
