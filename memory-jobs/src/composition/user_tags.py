"""Assemble the synchronous user-card Tag use cases."""

from src.application.user_tags.refresh import UserTagsUseCases
from src.composition.shared import SharedDependencies
from src.infrastructure.lock.background_reservation import RedisBackgroundReservation
from src.infrastructure.memory_enterprise_scene_names import MemoryEnterpriseSceneNames
from src.infrastructure.persistence.postgres.user_tags_repository import PostgresUserTagsRepository
from src.runtime import JobsRuntime


def build_user_tags_wiring(runtime: JobsRuntime, shared: SharedDependencies) -> UserTagsUseCases:
    return UserTagsUseCases(
        repository=PostgresUserTagsRepository(runtime.postgres.session_factory()),
        reservation=RedisBackgroundReservation(
            runtime.result_backend_redis, "user_tags:inflight", 600
        ),
        publisher=shared.publisher,
        uow=shared.unit_of_work,
        models=shared.chat_models,
        prompts=shared.prompts,
        scenes=MemoryEnterpriseSceneNames(runtime.memory_enterprise),
    )
