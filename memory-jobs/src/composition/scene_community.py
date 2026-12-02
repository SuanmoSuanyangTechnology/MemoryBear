"""Assemble the scene execution chain from this service's synchronous clients."""

from dataclasses import dataclass

from src.application.ports.publishing import UnitPublisher
from src.application.scene_community.run import RunSceneCommunityIncrementalUseCase
from src.application.scene_community.scan import ScanSceneCommunityPendingUseCase
from src.composition.shared import SharedDependencies
from src.infrastructure.lock.scene_community_lock import SceneCommunityRedisLocks
from src.infrastructure.persistence.neo4j.scene_community_storage import SceneStorage
from src.infrastructure.persistence.postgres.scene_community_config import (
    SqlAlchemySceneCommunityConfiguration,
)
from src.infrastructure.persistence.postgres.scene_community_display import (
    SqlAlchemySceneCommunityDisplay,
)
from src.infrastructure.persistence.postgres.scene_community_outbox import (
    SqlAlchemySceneCommunityOutbox,
)
from src.infrastructure.prompts.scene_community_resources import FrozenSceneCommunityResources
from src.infrastructure.scene_community_models import SceneCommunityModelService
from src.runtime import JobsRuntime


@dataclass(frozen=True, slots=True)
class SceneCommunityDependencies:
    configuration: SqlAlchemySceneCommunityConfiguration
    locks: SceneCommunityRedisLocks
    storage: SceneStorage
    models: SceneCommunityModelService
    resources: FrozenSceneCommunityResources
    display: SqlAlchemySceneCommunityDisplay
    publisher: UnitPublisher


class SceneCommunityWiring:
    def __init__(self, dependencies: SceneCommunityDependencies) -> None:
        self._dependencies = dependencies

    def incremental(self) -> RunSceneCommunityIncrementalUseCase:
        d = self._dependencies
        return RunSceneCommunityIncrementalUseCase(
            configuration=d.configuration,
            locks=d.locks,
            storage=d.storage,
            models=d.models,
            resources=d.resources,
            display=d.display,
            publisher=d.publisher,
        )

    def scan(self) -> ScanSceneCommunityPendingUseCase:
        d = self._dependencies
        return ScanSceneCommunityPendingUseCase(
            storage=d.storage, configuration=d.configuration, locks=d.locks, publisher=d.publisher
        )


def build_scene_community_wiring(
    runtime: JobsRuntime, shared: SharedDependencies
) -> SceneCommunityWiring:
    return SceneCommunityWiring(
        SceneCommunityDependencies(
            configuration=SqlAlchemySceneCommunityConfiguration(
                runtime.postgres, runtime.redis.client
            ),
            # API get_thread_safe_sync_redis uses REDIS_DB, not the Celery result DB.
            locks=SceneCommunityRedisLocks(lambda: runtime.redis.client()),
            storage=SceneStorage(
                runtime.neo4j, outbox_repository=SqlAlchemySceneCommunityOutbox(runtime.postgres)
            ),
            models=SceneCommunityModelService(runtime.postgres, runtime.model_service),
            resources=FrozenSceneCommunityResources(),
            display=SqlAlchemySceneCommunityDisplay(runtime.postgres),
            publisher=shared.publisher,
        )
    )
