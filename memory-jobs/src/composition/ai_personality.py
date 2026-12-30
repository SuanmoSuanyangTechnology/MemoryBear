from src.application.ai_personality.refresh import PersonalityUseCases
from src.composition.shared import SharedDependencies
from src.infrastructure.lock.ai_personality import PersonalityScanCursor
from src.infrastructure.lock.background_reservation import RedisBackgroundReservation
from src.infrastructure.memory_enterprise_ai_personality import EnterprisePersonality
from src.infrastructure.persistence.postgres.ai_personality import PostgresPersonalityConfig
from src.runtime import JobsRuntime


def build_ai_personality_wiring(
    runtime: JobsRuntime, shared: SharedDependencies
) -> PersonalityUseCases:
    backend = runtime.result_backend_redis
    return PersonalityUseCases(
        enterprise=EnterprisePersonality(runtime.memory_enterprise),
        config=PostgresPersonalityConfig(runtime.postgres),
        cursor=PersonalityScanCursor(backend),
        inflight=RedisBackgroundReservation(backend, "ai_personality:inflight", 600),
        running=RedisBackgroundReservation(backend, "ai_personality:running", 240),
        publisher=shared.publisher,
        models=shared.chat_models,
        prompts=shared.prompts,
    )
