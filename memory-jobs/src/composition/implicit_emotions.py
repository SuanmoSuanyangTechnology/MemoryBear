"""Compose scheduled implicit-profile and Dashboard initialization work."""

from src.application.implicit_emotions.generate import GenerateImplicitProfile
from src.application.implicit_emotions.refresh import ImplicitEmotionsUseCases
from src.composition.emotion import build_emotion_wiring
from src.composition.shared import SharedDependencies
from src.infrastructure.cache.write_watermarks import RedisMemoryWriteWatermarks
from src.infrastructure.lock.background_reservation import RedisBackgroundReservation
from src.infrastructure.persistence.neo4j.implicit_summary_source import Neo4jImplicitSummarySource
from src.infrastructure.persistence.postgres.implicit_emotions_repository import (
    PostgresImplicitEmotions,
)
from src.runtime import JobsRuntime


def build_implicit_emotions_wiring(
    runtime: JobsRuntime, shared: SharedDependencies
) -> ImplicitEmotionsUseCases:
    return ImplicitEmotionsUseCases(
        repository=PostgresImplicitEmotions(runtime.postgres.session_factory()),
        watermarks=RedisMemoryWriteWatermarks(
            runtime.result_backend_redis, legacy_redis=runtime.redis
        ),
        reservation=RedisBackgroundReservation(
            runtime.result_backend_redis, "implicit_emotions:inflight", 600
        ),
        publisher=shared.publisher,
        uow=shared.unit_of_work,
        profiles=GenerateImplicitProfile(
            Neo4jImplicitSummarySource(runtime.neo4j), shared.chat_models, shared.prompts
        ),
        emotions=build_emotion_wiring(runtime, shared).generate(),
    )
