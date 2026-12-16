"""Graph-write domain wiring.

One use case around five collaborators: the extraction prompts (templates), the
config reader that resolves the per-tenant llm model and extraction shape, the
synchronous Neo4j store, the storage outbox producer, and the scene-community
dispatcher.

Configuration, the model and the merge target are all resolved at execution
time, not at build time: a unit may sit in the queue while its config changes or
its user is merged, and the API resolves both at the start of the task. Every
adapter here holds only lazy client providers, so the container's eager build
opens no connection.
"""

from __future__ import annotations

import logging
import uuid
from collections.abc import Callable
from dataclasses import dataclass

from src.application.outbox.enqueue import EnqueueOutboxEventsUseCase
from src.application.ports.outbox.outbox_write import (
    OutboxEnqueueError,
    OutboxEventDraft,
)
from src.application.ports.shared.publishing import Priority
from src.application.ports.write.alerts import AlertTarget
from src.application.ports.write.graph import (
    WriteGraphPayload,
    WriteGraphResult,
)
from src.application.write.graph.embedding import GraphEmbeddingStep
from src.application.write.graph.extractor import ExtractionFailed, LlmGraphExtractor
from src.application.write.graph.graph_pipeline import GraphWritePipeline
from src.application.write.graph.post_commit import GraphPostCommitHooks
from src.application.write.graph.summary import LlmMemorySummaryGenerator
from src.application.write.resolve_target import ResolveWriteTargetUseCase
from src.composition.shared import SharedDependencies
from src.domain.shared.ids import ModelConfigId, TenantId
from src.domain.write_alerts import ExtractionAlert
from src.infrastructure.cache.write_watermarks import RedisWriteWatermarkWriter
from src.infrastructure.llm.embedding_factory import ModelServiceEmbeddingFactory
from src.infrastructure.persistence.neo4j.dialogue_emotions import Neo4jDialogueEmotions
from src.infrastructure.persistence.neo4j.graph_store import Neo4jGraphStore
from src.infrastructure.persistence.neo4j.memory_count import Neo4jMemoryNodeCount
from src.infrastructure.persistence.neo4j.statement_emotion_backfill import (
    Neo4jStatementEmotionBackfill,
)
from src.infrastructure.persistence.postgres.end_user_memory_count import (
    PostgresEndUserMemoryCount,
)
from src.infrastructure.persistence.postgres.end_user_write_time import (
    PostgresEndUserWriteTime,
)
from src.infrastructure.persistence.postgres.graph_extraction_config import (
    PostgresGraphExtractionConfigReader,
)
from src.infrastructure.persistence.postgres.identity_merge_resolver import (
    PostgresIdentityMergeResolver,
)
from src.infrastructure.persistence.postgres.outbox_writer import PostgresOutboxWriter
from src.infrastructure.prompts.graph_extraction import JinjaGraphExtractionPrompts
from src.infrastructure.write_alert_reporter import build_extraction_alert_reporter
from src.runtime import JobsRuntime

logger = logging.getLogger(__name__)

#: Marks a dispatch that follows a committed write, as opposed to the batch
#: threshold. The reader's batch gate only applies to ``threshold``, which is
#: what the API does: it dispatches clustering after every dedup, not in batches.
_CLUSTER_TRIGGER_AFTER_WRITE = "write"


@dataclass(frozen=True, slots=True)
class GraphWriteDependencies:
    """Everything the graph-write handler needs, already assembled."""

    execute: Callable[[WriteGraphPayload], WriteGraphResult]
    resolve_target: ResolveWriteTargetUseCase


class GraphWriteWiring:
    """Build this domain's handler inputs from its dependencies."""

    def __init__(self, dependencies: GraphWriteDependencies) -> None:
        self._dependencies = dependencies

    def execute(self) -> Callable[[WriteGraphPayload], WriteGraphResult]:
        return self._dependencies.execute

    def resolve_target(self) -> ResolveWriteTargetUseCase:
        return self._dependencies.resolve_target


def build_graph_write_dependencies(
    runtime: JobsRuntime, shared: SharedDependencies
) -> GraphWriteDependencies:
    """Assemble the graph-write path from shared services and runtime clients."""

    session_factory = runtime.postgres.session_factory()
    enqueue_outbox = EnqueueOutboxEventsUseCase(PostgresOutboxWriter(session_factory))
    config_reader = PostgresGraphExtractionConfigReader(session_factory)
    prompts = JinjaGraphExtractionPrompts()
    store = Neo4jGraphStore(lambda: runtime.neo4j.driver())
    embedding_factory = ModelServiceEmbeddingFactory(runtime.model_service)
    #: The open build logs; an enterprise deployment posts to the notification
    #: center. Neither raises, so a dead channel cannot fail a committed write.
    alerts = build_extraction_alert_reporter(runtime.memory_enterprise)
    post_commit = GraphPostCommitHooks(
        mark_done=RedisWriteWatermarkWriter(runtime.redis).mark_done,
        touch_write_time=PostgresEndUserWriteTime(session_factory).touch,
        sync_memory_count=_memory_count_sync(runtime, session_factory),
    )

    def publish_node_event(label: str, node_id: str, operation: str) -> None:
        """Queue one projection event per node the commit actually changed.

        Neo4j is already authoritative here, so a failed enqueue is reported as
        ``OutboxEnqueueError(primary_committed=True)`` rather than looking like a
        failed write; the reason carries only the exception type.
        """

        if not node_id:
            return
        draft = OutboxEventDraft(
            id=uuid.uuid4(), label=label, node_id=node_id, operation=operation
        )
        try:
            enqueue_outbox.execute([draft])
        except Exception as exc:  # noqa: BLE001 - re-raised as the typed failure
            logger.exception(
                "graph outbox enqueue failed label=%s node_id=%s", label, node_id
            )
            raise OutboxEnqueueError([draft.id], type(exc).__name__) from None

    def emit_statement_upserts(statement_ids) -> None:
        """Project the statements the hand-shake backfilled, one event each."""

        for statement_id in statement_ids:
            publish_node_event("Statement", statement_id, "upsert")

    def dispatch_cluster(end_user_id: str, config_id: str) -> None:
        """Ask the scene-community worker to fold this write into the graph."""

        del config_id  # the worker re-reads the config by the user it acts for
        shared.publisher.publish_scene_community(
            end_user_id=end_user_id,
            trigger=_CLUSTER_TRIGGER_AFTER_WRITE,
            priority=Priority.BACKGROUND,
        )

    def report_alert(alert: ExtractionAlert, target: AlertTarget) -> None:
        """Hand one classified failure to the notification channel, if any."""

        alerts.report(alert, target)

    def execute(unit: WriteGraphPayload) -> WriteGraphResult:
        config = config_reader.read(unit.config_id)
        tenant = TenantId(uuid.UUID(config.tenant_id))
        model = shared.chat_models.chat_model(
            ModelConfigId(uuid.UUID(config.llm_model_id)), tenant
        )
        embedder = embedding_factory.embedding_model(
            ModelConfigId(uuid.UUID(config.embedding_model_id)), tenant
        )

        def alert_target() -> AlertTarget:
            """Identify the write an alert belongs to.

            ``operation_id`` is the message id the producer sends, which is what
            the API uses: it is the only value stable across a replay, so the
            obligation dedupes instead of stacking. The model name is left empty
            because the config reader resolves model *ids* only; the enterprise
            side treats it as optional display data.
            """

            return AlertTarget(
                tenant_id=str(tenant),
                workspace_id=unit.workspace_id,
                end_user_id=unit.end_user_id,
                operation_id=str(
                    unit.target_message.get("memory_message_id") or ""
                ),
            )

        pipeline = GraphWritePipeline(
            extractor=LlmGraphExtractor(
                model=model,
                prompts=prompts,
                granularity=config.statement_granularity,
                include_dialogue_context=config.include_dialogue_context,
                max_dialogue_context_chars=config.max_dialogue_context_chars,
            ),
            store=store,
            publish=publish_node_event,
            dispatch_cluster=dispatch_cluster,
            on_committed=post_commit,
            # The same embedder serves the node vectors and the summaries; the
            # step truncates document text through ``LimitedEmbeddingModel``.
            embeddings=GraphEmbeddingStep(embed=embedder.embed_documents),
            # Step 3.4 reads the fast write's emotion before commit; Step 4.1
            # backfills whatever a late fast write left empty afterwards.
            emotions=Neo4jDialogueEmotions(lambda: runtime.neo4j.driver()),
            emotion_backfill=Neo4jStatementEmotionBackfill(
                lambda: runtime.neo4j, emit_upsert=emit_statement_upserts
            ),
            emotion_enabled=config.emotion_enabled,
            summaries=LlmMemorySummaryGenerator(
                model=model,
                prompts=prompts,
                embed=lambda text: embedder.embed_documents([text])[0],
            ),
        )

        try:
            result = pipeline.execute(unit)
        except ExtractionFailed as exc:
            # API parity: only a classified extraction failure becomes a user
            # alert; anything else (config, storage, a bug) is not reported —
            # it would either be unrenderable or blame the model for it.
            report_alert(exc.alert, alert_target())
            raise
        if result.degraded_alert is not None:
            report_alert(result.degraded_alert, alert_target())
        return result

    return GraphWriteDependencies(
        execute=execute,
        resolve_target=ResolveWriteTargetUseCase(
            PostgresIdentityMergeResolver(session_factory)
        ),
    )


def _memory_count_sync(
    runtime: JobsRuntime, session_factory
) -> Callable[[str], None]:
    """Read the authoritative Neo4j total and store it on the end user.

    Counted after the commit, so the number the dashboard reads includes the
    graph this unit just wrote.
    """

    counts = Neo4jMemoryNodeCount(lambda: runtime.neo4j.driver())
    store = PostgresEndUserMemoryCount(session_factory)

    def sync(end_user_id: str) -> None:
        store.update(end_user_id, counts.total(end_user_id))

    return sync


def build_graph_write_wiring(
    runtime: JobsRuntime, shared: SharedDependencies
) -> GraphWriteWiring:
    """Build the domain facade from its own adapters and the shared services."""

    return GraphWriteWiring(build_graph_write_dependencies(runtime, shared))


__all__ = [
    "GraphWriteDependencies",
    "GraphWriteWiring",
    "build_graph_write_dependencies",
    "build_graph_write_wiring",
]
