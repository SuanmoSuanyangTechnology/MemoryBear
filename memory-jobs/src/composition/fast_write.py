"""Fast-write domain wiring.

The fast path is a small graph of adapters around one use case: the model-service
embedding factory, the Dialogue writer (with the storage outbox producer), the
BERT emotion branch, the statement-emotion hand-shake, the PG activity
projection, the scene store/predictor/dispatcher, and the merge resolver.

Every adapter holds only lazy client providers; nothing connects at build time.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any

from src.application.outbox.enqueue import EnqueueOutboxEventsUseCase
from src.application.ports.outbox.outbox_write import (
    OutboxEnqueueError,
    OutboxEventDraft,
)
from src.application.write.fast.fast_write import FastWriteResult
from src.application.write.fast.native_fast_write import NativeFastWriteExecutor
from src.application.write.resolve_target import ResolveWriteTargetUseCase
from src.composition.shared import SharedDependencies
from src.infrastructure.fast_write_emotion import FastWriteEmotionClassifier
from src.infrastructure.llm.embedding_factory import ModelServiceEmbeddingFactory
from src.infrastructure.memory_enterprise_extraction_alerts import (
    MemoryEnterpriseExtractionAlerts,
)
from src.infrastructure.persistence.neo4j.fast_dialogue_writer import (
    Neo4jFastDialogueWriter,
)
from src.infrastructure.persistence.neo4j.statement_emotion_backfill import (
    Neo4jStatementEmotionBackfill,
)
from src.infrastructure.persistence.postgres.fast_dialogue_activity import (
    PostgresFastDialogueActivityProjector,
)
from src.infrastructure.persistence.postgres.identity_merge_resolver import (
    PostgresIdentityMergeResolver,
)
from src.infrastructure.persistence.postgres.memory_config_reader import (
    PostgresMemoryConfigReader,
)
from src.infrastructure.persistence.postgres.outbox_writer import PostgresOutboxWriter
from src.infrastructure.persistence.postgres.scene_context_store import (
    PostgresSceneContextStore,
)
from src.infrastructure.scene_continuity_bert import SceneContinuityBertClient
from src.runtime import JobsRuntime

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class FastWriteDependencies:
    """Everything the fast-write handler needs, already assembled."""

    run: Callable[[Mapping[str, Any]], FastWriteResult]
    resolve_target: ResolveWriteTargetUseCase


class FastWriteWiring:
    """Build this domain's handler inputs from its dependencies."""

    def __init__(self, dependencies: FastWriteDependencies) -> None:
        self._dependencies = dependencies

    def run(self) -> Callable[[Mapping[str, Any]], FastWriteResult]:
        return self._dependencies.run

    def resolve_target(self) -> ResolveWriteTargetUseCase:
        return self._dependencies.resolve_target


def build_fast_write_dependencies(
    runtime: JobsRuntime, shared: SharedDependencies
) -> FastWriteDependencies:
    """Assemble the fast path from shared services and runtime clients."""

    settings = shared.settings
    session_factory = runtime.postgres.session_factory()
    enqueue_outbox = EnqueueOutboxEventsUseCase(PostgresOutboxWriter(session_factory))

    def emit_dialogue_upsert(node_id: str) -> None:
        """API parity: every fast-write Dialogue is projected to ES too.

        The Neo4j commit already happened, so an enqueue failure is reported as
        ``OutboxEnqueueError(primary_committed=True)`` instead of looking like a
        failed write. The reason carries only the exception type, never SQL
        parameters or node content.
        """

        if not node_id:
            return
        draft = OutboxEventDraft(
            id=uuid.uuid4(),
            label="Dialogue",
            node_id=node_id,
            operation="upsert",
        )
        try:
            enqueue_outbox.execute([draft])
        except Exception as exc:  # noqa: BLE001 - re-raised as the typed failure
            # Keep the traceback in the log; the typed error stays terse so no
            # SQL parameters or node content leak into the task result.
            logger.exception("dialogue outbox enqueue failed node_id=%s", node_id)
            raise OutboxEnqueueError([draft.id], type(exc).__name__) from None

    def emit_statement_upserts(projected) -> None:
        """Publish the projections Neo4j just committed for backfilled Statements.

        Each event reuses the id Neo4j stored on the node, so a failed publish
        can be resumed by the next write attempt and a successful one clears
        exactly the markers it published.
        """

        drafts = [
            OutboxEventDraft(
                id=uuid.UUID(str(event_id)),
                label="Statement",
                node_id=node_id,
                operation="upsert",
            )
            for node_id, event_id in projected
        ]
        try:
            enqueue_outbox.execute(drafts)
        except Exception as exc:  # noqa: BLE001 - re-raised as the typed failure
            logger.exception("statement outbox enqueue failed count=%s", len(drafts))
            raise OutboxEnqueueError(
                [draft.id for draft in drafts], type(exc).__name__
            ) from None

    scene_predict = SceneContinuityBertClient(
        url=settings.scene_continuity_url,
        model=settings.scene_continuity_model,
        api_key=settings.scene_continuity_api_key,
        timeout_seconds=settings.scene_continuity_timeout_seconds,
    )
    activity_projector = PostgresFastDialogueActivityProjector(
        neo4j_provider=lambda: runtime.neo4j,
        session_factory=session_factory,
    )
    emotion_classifier = FastWriteEmotionClassifier(
        redis_provider=lambda: runtime.redis.client(),
        url=settings.fast_write_emotion_url,
        api_key=settings.fast_write_emotion_api_key,
        model=settings.fast_write_emotion_model,
        timeout_seconds=settings.fast_write_emotion_timeout_seconds,
        # API parity: GPUStack and the LLM fallback share this budget, not the
        # HTTP client timeout.
        total_timeout_seconds=settings.fast_write_emotion_total_timeout_seconds,
    )
    config_reader = PostgresMemoryConfigReader(session_factory)

    executor = NativeFastWriteExecutor(
        Neo4jFastDialogueWriter(lambda: runtime.neo4j, outbox=emit_dialogue_upsert),
        emotion=emotion_classifier,
        backfill=Neo4jStatementEmotionBackfill(
            lambda: runtime.neo4j, emit_upsert=emit_statement_upserts
        ),
        activity=activity_projector,
        scene_store=PostgresSceneContextStore(session_factory),
        scene_predict=scene_predict,
        scene_summary_publisher=shared.publisher,
        # Emotion/scene switches are config-derived; the worker reads them by
        # config_id so a replayed message sees the current setting.
        config_reader=config_reader,
        # API parity: the emotion branch's wall-clock cap
        # (``FAST_WRITE_EMOTION_TOTAL_TIMEOUT_SECONDS``), not the HTTP timeout.
        emotion_total_timeout_seconds=settings.fast_write_emotion_total_timeout_seconds,
        # The scene fallback reuses the model-service chat seam and the prompt
        # catalog, so its answer contract matches the API's fallback.
        chat_models=shared.chat_models,
        prompts=shared.prompts,
        scene_llm_timeout_seconds=settings.fast_write_scene_llm_timeout_seconds,
        scene_total_timeout_seconds=settings.fast_write_scene_total_timeout_seconds,
        scene_llm_max_retries=settings.fast_write_scene_llm_max_retries,
        extraction_alerts=MemoryEnterpriseExtractionAlerts(
            runtime.memory_enterprise
        ),
    )
    embedding_factory = ModelServiceEmbeddingFactory(runtime.model_service)

    def run_fast_write(payload: Mapping[str, Any]) -> FastWriteResult:
        return executor.execute(payload, embedding_factory=embedding_factory)

    return FastWriteDependencies(
        run=run_fast_write,
        resolve_target=ResolveWriteTargetUseCase(
            PostgresIdentityMergeResolver(session_factory)
        ),
    )


def build_fast_write_wiring(
    runtime: JobsRuntime, shared: SharedDependencies
) -> FastWriteWiring:
    """Build the domain facade from its own adapters and the shared services."""

    return FastWriteWiring(build_fast_write_dependencies(runtime, shared))


__all__ = [
    "FastWriteDependencies",
    "FastWriteWiring",
    "build_fast_write_dependencies",
    "build_fast_write_wiring",
]
