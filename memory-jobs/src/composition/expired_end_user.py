"""Assemble the expired temporary end-user cleanup use cases."""

from src.application.expired_end_user.soft_delete import ExpiredEndUserUseCases
from src.composition.shared import SharedDependencies
from src.infrastructure.lock.expired_end_user import RedisExpiredEndUserCoordination
from src.infrastructure.persistence.postgres.expired_end_user_repository import (
    PostgresExpiredEndUserRepository,
)
from src.runtime import JobsRuntime


def build_expired_end_user_wiring(
    runtime: JobsRuntime, shared: SharedDependencies
) -> ExpiredEndUserUseCases:
    return ExpiredEndUserUseCases(
        repository=PostgresExpiredEndUserRepository(runtime.postgres.session_factory()),
        coordination=RedisExpiredEndUserCoordination(
            reservation_redis=runtime.result_backend_redis,
            write_lock_redis=runtime.redis,
        ),
        publisher=shared.publisher,
    )
