"""Use the worker's own synchronous clients, acquired only when a job runs."""

# 依赖组装：将现有 Redis、PostgreSQL、Neo4j、模型服务、发布器与画像写入锁注入派发和执行流程。

from dataclasses import dataclass
from functools import partial

from src.application.field_backfill.dispatch import dispatch_backfill
from src.application.field_backfill.execute import FieldBackfillWorker
from src.application.ports.field_backfill import BackfillSession
from src.composition.shared import SharedDependencies
from src.infrastructure.field_backfill.backfill_state import BackfillState
from src.infrastructure.field_backfill.extraction import extract_facts
from src.infrastructure.field_backfill.publishing import JobPublisher
from src.infrastructure.lock.metadata_write_lock import MetadataWriteLock
from src.infrastructure.persistence.postgres.field_backfill_profile_repository import (
    backfill_session,
)
from src.runtime import JobsRuntime


@dataclass(frozen=True, slots=True)
class FieldBackfillWiring:
    host: JobsRuntime
    publisher: JobPublisher

    def _dependencies(self) -> tuple[BackfillState, BackfillSession]:
        # 开关只控制 Beat。显式投递仍可消费，缺少校验配置时不领取、不写回。
        host = self.host
        if (
            not host.memory_enterprise.enabled
            or not host.settings.memory_internal_token.get_secret_value()
        ):
            raise RuntimeError("Field backfill requires a configured scope service and token")
        state = BackfillState(host.redis.client(), host.settings)
        return state, partial(backfill_session, host.postgres, state)

    def dispatch(self) -> None:
        state, session = self._dependencies()
        dispatch_backfill(
            state, session, self.publisher, self.host.memory_enterprise.backfill_scope
        )

    def execute(self, run_id: str, user: str, token: str) -> str:
        state, session = self._dependencies()
        worker = FieldBackfillWorker(
            session,
            state,
            self.publisher,
            self.host.memory_enterprise.backfill_scope,
            partial(extract_facts, self.host.model_service, self.host.neo4j),
            MetadataWriteLock(self.host.redis.client),
        )
        return worker.execute(run_id, user, token)


def build_field_backfill_wiring(
    host: JobsRuntime, shared: SharedDependencies
) -> FieldBackfillWiring:
    return FieldBackfillWiring(host, JobPublisher())
