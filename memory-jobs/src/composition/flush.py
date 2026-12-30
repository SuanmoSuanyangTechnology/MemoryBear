"""Fallback write sweep domain wiring.

The sweep is a producer: it reads the host's tables through one repository,
reads the shared Redis markers, and admits the graph-write units through
``GraphWriteAdmitter``. Nothing connects at build time; the runtime's lazy
clients open on first use inside the worker that serves the task.
"""

from __future__ import annotations

from dataclasses import dataclass

from task_bridge.mem_router import TaskPriority

from src.application.flush_conversation import FlushConversationsUseCase
from src.composition.shared import SharedDependencies
from src.infrastructure.admission.celery_dispatcher import CeleryJobDispatcher
from src.infrastructure.admission.graph_write_admitter import GraphWriteAdmitter
from src.infrastructure.conversation_sweep_state import RedisConversationSweepState
from src.infrastructure.persistence.postgres.conversation_flush_repository import (
    ConversationFlushRepository,
)
from src.infrastructure.write_qps import WriteQpsResolver
from src.runtime import JobsRuntime


@dataclass(frozen=True, slots=True)
class FlushDependencies:
    """Everything the fallback sweep needs, including this domain's adapters."""

    use_case: FlushConversationsUseCase


def build_flush_dependencies(
    runtime: JobsRuntime, shared: SharedDependencies
) -> FlushDependencies:
    """Assemble this domain's graph from shared services and runtime clients."""

    return FlushDependencies(
        use_case=FlushConversationsUseCase(
            store=ConversationFlushRepository(runtime.postgres.session_factory()),
            activity=RedisConversationSweepState(
                client_provider=lambda: runtime.redis.client()
            ),
            submitter=GraphWriteAdmitter(
                client_provider=lambda: runtime.redis.client(),
                dispatcher=CeleryJobDispatcher(),
            ),
            qps=WriteQpsResolver(
                settings=shared.settings, enterprise=runtime.memory_enterprise
            ),
            # API parity: the graph write is admitted at NORMAL priority.
            priority=int(TaskPriority.NORMAL),
        )
    )


class FlushWiring:
    """Build this domain's use cases from its dependencies."""

    def __init__(self, dependencies: FlushDependencies) -> None:
        self._dependencies = dependencies

    def flush_conversation(self) -> FlushConversationsUseCase:
        return self._dependencies.use_case


def build_flush_wiring(
    runtime: JobsRuntime, shared: SharedDependencies
) -> FlushWiring:
    """Build the domain facade from its own adapters and the shared services."""

    return FlushWiring(build_flush_dependencies(runtime, shared))


__all__ = [
    "FlushDependencies",
    "FlushWiring",
    "build_flush_dependencies",
    "build_flush_wiring",
]