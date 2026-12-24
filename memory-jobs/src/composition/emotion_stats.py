"""Assemble dialogue emotion jobs using the API's Celery backend Redis namespace."""

import logging

from src.application.emotion_stats import EmotionStats
from src.composition.shared import SharedDependencies
from src.infrastructure.lock.background_reservation import RedisBackgroundReservation
from src.infrastructure.persistence.neo4j.dialogue_emotion import Neo4jDialogueEmotionSource
from src.infrastructure.persistence.postgres.emotion_stats import PostgresEmotionStats
from src.runtime import JobsRuntime

logger = logging.getLogger(__name__)


def build_emotion_stats_wiring(runtime: JobsRuntime, shared: SharedDependencies) -> EmotionStats:
    redis = runtime.result_backend_redis
    lock = RedisBackgroundReservation(redis, "emotion_stats:inflight", 1800)

    def reservation() -> RedisBackgroundReservation | None:
        # Only construction is best effort. GET/SET failures reach the task as in the API.
        try:
            return lock if redis.client() is not None else None
        except Exception:
            logger.exception("Emotion stats Redis client unavailable")
            return None

    return EmotionStats(
        repository=PostgresEmotionStats(runtime.postgres.session_factory()),
        source=Neo4jDialogueEmotionSource(runtime.neo4j),
        reservation=reservation,
        publisher=shared.publisher,
    )
