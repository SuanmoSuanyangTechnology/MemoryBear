"""Graph-write domain wiring.

One use case around the extraction prompts/config reader, the synchronous
Neo4j store/outbox producer, and the API-parity preprocessing collaborators
(pruning, multimodal file summaries, classifier, permanent-memory slots).

Configuration, the model and the merge target are all resolved at execution
time, not at build time: a unit may sit in the queue while its config changes or
its user is merged, and the API resolves both at the start of the task. Every
adapter here holds only lazy client providers, so the container's eager build
opens no connection.
"""

from __future__ import annotations

import inspect
import logging
import uuid
from collections.abc import Callable, Sequence
from dataclasses import dataclass

from src.application.outbox.enqueue import EnqueueOutboxEventsUseCase
from src.application.ports.outbox.outbox_write import (
    OutboxEnqueueError,
    OutboxEventDraft,
)
from src.application.ports.write.alerts import AlertTarget
from src.application.ports.write.graph import (
    WriteGraphPayload,
    WriteGraphResult,
)
from src.application.write.graph.classifier import StatementClassifier
from src.application.write.graph.extractor import ExtractionFailed, LlmGraphExtractor
from src.application.write.graph.graph_pipeline import GraphWritePipeline
from src.application.write.graph.post_commit import GraphPostCommitHooks
from src.application.write.graph.preference.engine import PreferenceEngine
from src.application.write.graph.snapshot import WriteSnapshotRecorder
from src.application.write.graph.summary import LlmMemorySummaryGenerator
from src.application.write.resolve_target import ResolveWriteTargetUseCase
from src.composition.shared import SharedDependencies
from src.domain.shared.ids import ModelConfigId, TenantId
from src.domain.write_alerts import ExtractionAlert
from src.infrastructure.cache.activity_stats_cache import RedisActivityStatsCache
from src.infrastructure.cache.forget_candidates import RedisForgetCandidates
from src.infrastructure.cache.write_watermarks import RedisWriteWatermarkWriter
from src.infrastructure.end_user_memory_count_sync import EndUserMemoryCountSync
from src.infrastructure.extract_pruning_client import ExtractPruningClient
from src.infrastructure.file_service import FileServiceClient, FileServiceSnapshotUploader
from src.infrastructure.graph_file_preprocessor import GraphFilePreprocessor
from src.infrastructure.llm.embedding_factory import ModelServiceEmbeddingFactory
from src.infrastructure.permanent_memory import PermanentMemoryAllocator
from src.infrastructure.persistence.neo4j.dialogue_emotions import Neo4jDialogueEmotions
from src.infrastructure.persistence.neo4j.graph_store import Neo4jGraphStore
from src.infrastructure.persistence.neo4j.graph_write_extras import (
    Neo4jAssistantAliasReader,
    Neo4jPermanentStatementCounter,
)
from src.infrastructure.persistence.neo4j.memory_count import Neo4jMemoryNodeCount
from src.infrastructure.persistence.neo4j.preference_store import Neo4jPreferenceStore
from src.infrastructure.persistence.neo4j.statement_emotion_backfill import (
    Neo4jStatementEmotionBackfill,
)
from src.infrastructure.persistence.postgres.end_user_memory_count import (
    PostgresEndUserMemoryCount,
)
from src.infrastructure.persistence.postgres.end_user_write_time import (
    PostgresEndUserWriteTime,
)
from src.infrastructure.persistence.postgres.engine_display import (
    PostgresEngineDisplayWriter,
)
from src.infrastructure.persistence.postgres.graph_extraction_config import (
    PostgresGraphExtractionConfigReader,
)
from src.infrastructure.persistence.postgres.identity_merge_resolver import (
    PostgresIdentityMergeResolver,
)
from src.infrastructure.persistence.postgres.memory_display_record import (
    PostgresDialogueSummaryDisplay,
)
from src.infrastructure.persistence.postgres.outbox_writer import PostgresOutboxWriter
from src.infrastructure.persistence.postgres.preference_display import (
    PostgresPreferenceDisplayWriter,
)
from src.infrastructure.persistence.postgres.preference_gate import (
    PostgresPreferenceDomainLookup,
)
from src.infrastructure.persistence.postgres.pruning_message_store import (
    PostgresPruningMessageStore,
)
from src.infrastructure.preference_domain_lookup import (
    MemoryEnterprisePreferenceDomainLookup,
)
from src.infrastructure.prompts.graph_extraction import JinjaGraphExtractionPrompts
from src.infrastructure.prompts.preference_ontology import (
    BundledPreferenceOntologyLoader,
)
from src.infrastructure.prompts.preference_prompts import JinjaPreferencePrompts
from src.infrastructure.write_alert_reporter import build_extraction_alert_reporter
from src.runtime import JobsRuntime

logger = logging.getLogger(__name__)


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

    settings = shared.settings
    session_factory = runtime.postgres.session_factory()
    enqueue_outbox = EnqueueOutboxEventsUseCase(PostgresOutboxWriter(session_factory))
    config_reader = PostgresGraphExtractionConfigReader(session_factory)
    prompts = JinjaGraphExtractionPrompts()
    store = Neo4jGraphStore(lambda: runtime.neo4j.driver())
    embedding_factory = ModelServiceEmbeddingFactory(runtime.model_service)
    alerts = build_extraction_alert_reporter(runtime.memory_enterprise)
    pruning_store = PostgresPruningMessageStore(session_factory)
    extract_pruning_client = ExtractPruningClient(settings)
    file_service_client = FileServiceClient(settings)
    file_preprocessor = GraphFilePreprocessor(
        session_factory=session_factory,
        settings=settings,
        chat_models=shared.chat_models,
        file_service=file_service_client,
    )
    assistant_alias_reader = Neo4jAssistantAliasReader(
        lambda: runtime.neo4j.driver()
    )
    permanent_memory = PermanentMemoryAllocator(
        session_factory=session_factory,
        counter=Neo4jPermanentStatementCounter(lambda: runtime.neo4j.driver()),
        settings=settings,
        enterprise=runtime.memory_enterprise,
    )
    post_commit = GraphPostCommitHooks(
        mark_done=RedisWriteWatermarkWriter(runtime.redis).mark_done,
        touch_write_time=PostgresEndUserWriteTime(session_factory).touch,
        sync_memory_count=_memory_count_sync(
            runtime, session_factory, permanent_memory.total_memory_limit
        ),
    )

    def publish_node_events(events: Sequence[tuple[str, str, str]]) -> None:
        """Queue one commit's projection events in a single outbox batch.

        API parity: ``WriteRouter`` enqueues every changed node through one
        ``enqueue_events`` call / one PostgreSQL transaction, so a failure
        leaves no partial event batch behind.
        """

        drafts = [
            OutboxEventDraft(
                id=uuid.uuid4(), label=label, node_id=node_id, operation=operation
            )
            for label, node_id, operation in events
            if node_id
        ]
        if not drafts:
            return
        try:
            enqueue_outbox.execute(drafts)
        except Exception as exc:  # noqa: BLE001
            logger.exception("graph outbox enqueue failed events=%s", len(drafts))
            raise OutboxEnqueueError(
                [draft.id for draft in drafts], type(exc).__name__
            ) from None

    def publish_node_event(label: str, node_id: str, operation: str) -> None:
        publish_node_events([(label, node_id, operation)])

    def emit_statement_upserts(projected: Sequence[tuple[str, str]]) -> None:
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
            if node_id and event_id
        ]
        if not drafts:
            return
        try:
            enqueue_outbox.execute(drafts)
        except Exception as exc:  # noqa: BLE001
            logger.exception("graph outbox enqueue failed events=%s", len(drafts))
            raise OutboxEnqueueError(
                [draft.id for draft in drafts], type(exc).__name__
            ) from None

    preference_lookup = MemoryEnterprisePreferenceDomainLookup(
        enterprise=runtime.memory_enterprise,
        local=PostgresPreferenceDomainLookup(
            session_factory, deployment_mode=settings.deployment_mode
        ),
    )
    preference_store = Neo4jPreferenceStore(
        lambda: runtime.neo4j.driver(),
        publish=lambda node_id: publish_node_event("Preference", node_id, "upsert"),
    )
    preference_display = PostgresPreferenceDisplayWriter(session_factory)
    preference_prompts = JinjaPreferencePrompts()
    preference_ontology = BundledPreferenceOntologyLoader()
    stats_cache = RedisActivityStatsCache(runtime.redis)
    engine_display = PostgresEngineDisplayWriter(session_factory)
    display_records = PostgresDialogueSummaryDisplay(session_factory)

    def report_alert(alert: ExtractionAlert, target: AlertTarget) -> None:
        alerts.report(alert, target)

    def execute(unit: WriteGraphPayload) -> WriteGraphResult:
        config = config_reader.read(unit.config_id)
        tenant = TenantId(uuid.UUID(config.tenant_id))
        chat_kwargs: dict[str, object] = {}
        try:
            parameters = inspect.signature(
                shared.chat_models.chat_model
            ).parameters.values()
            if "default_params" in {p.name for p in parameters} or any(
                p.kind is inspect.Parameter.VAR_KEYWORD for p in parameters
            ):
                # API parity: WritePipeline builds the shared LLM client with
                # statement_extraction.temperature (default 0.0).
                chat_kwargs["default_params"] = {"temperature": 0.0}
        except (TypeError, ValueError):
            chat_kwargs["default_params"] = {"temperature": 0.0}
        model = shared.chat_models.chat_model(
            ModelConfigId(uuid.UUID(config.llm_model_id)),
            tenant,
            **chat_kwargs,
        )
        embedder = embedding_factory.embedding_model(
            ModelConfigId(uuid.UUID(config.embedding_model_id)), tenant
        )
        classifier = StatementClassifier(
            bert_url=settings.bert_url,
            statement_type_api_key=settings.statement_type_classifier_api_key,
            statement_type_model=settings.statement_type_classifier_model,
            temporal_type_api_key=settings.temporal_type_classifier_api_key,
            temporal_type_model=settings.temporal_type_classifier_model,
            unsolved_reference_api_key=settings.unsolved_reference_classifier_api_key,
            unsolved_reference_model=settings.unsolved_reference_classifier_model,
            timeout_seconds=settings.statement_classifier_timeout_seconds,
        )

        def alert_target(model_name: str = "") -> AlertTarget:
            return AlertTarget(
                tenant_id=str(tenant),
                workspace_id=unit.workspace_id,
                end_user_id=unit.end_user_id,
                operation_id=str(
                    unit.target_message.get("memory_message_id") or ""
                ),
                model_name=model_name,
            )

        snapshot_uploader = FileServiceSnapshotUploader(
            file_service_client,
            tenant_id=config.tenant_id,
            workspace_id=config.workspace_id or unit.workspace_id or None,
            actor_id=unit.end_user_id,
        )

        def snapshot_recorder_factory(**kwargs: object) -> WriteSnapshotRecorder:
            return WriteSnapshotRecorder(
                uploader=snapshot_uploader,
                enabled=settings.extract_snapshot_enabled,
                **kwargs,
            )

        preference = PreferenceEngine(
            enabled=config.preference_engine_enabled,
            tenant_id=config.tenant_id,
            workspace_id=config.workspace_id,
            custom_keywords=config.preference_custom_keywords,
            end_user_id=unit.end_user_id,
            llm_client=model,
            prompts=preference_prompts,
            ontology_loader=preference_ontology,
            store=preference_store,
            display=preference_display,
            domain_lookup=preference_lookup,
            gate_timeout_seconds=settings.preference_gate_timeout_seconds,
            write_timeout_seconds=settings.preference_write_timeout_seconds,
        )

        pipeline = GraphWritePipeline(
            extractor=LlmGraphExtractor(
                model=model,
                prompts=prompts,
                granularity=config.statement_granularity,
                include_dialogue_context=config.include_dialogue_context,
                max_dialogue_context_chars=config.max_dialogue_context_chars,
                classifier=classifier,
                model_name=config.llm_model_name,
            ),
            store=store,
            publish=publish_node_event,
            publish_batch=publish_node_events,
            on_committed=post_commit,
            embedder=embedder,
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
            chunker_strategy=config.chunker_strategy,
            pruning_enabled=config.pruning_enabled,
            pruning_threshold=config.pruning_threshold,
            pruning_store=pruning_store,
            extract_pruning_client=extract_pruning_client,
            file_preprocessor=file_preprocessor,
            memory_config=config,
            llm_client=model,
            assistant_alias_fetcher=assistant_alias_reader,
            permanent_memory=permanent_memory,
            preference=preference,
            stats_cache=stats_cache,
            engine_display=engine_display,
            display_records=display_records,
            snapshot_recorder_factory=snapshot_recorder_factory,
        )

        try:
            result = pipeline.execute(unit)
        except ExtractionFailed as exc:
            report_alert(exc.alert, alert_target(config.llm_model_name))
            raise
        if result.degraded_alert is not None:
            report_alert(
                result.degraded_alert, alert_target(config.embedding_model_name)
            )
        return result

    return GraphWriteDependencies(
        execute=execute,
        resolve_target=ResolveWriteTargetUseCase(
            PostgresIdentityMergeResolver(session_factory)
        ),
    )


def _memory_count_sync(
    runtime: JobsRuntime,
    session_factory,
    memory_limit_resolver: Callable[[str], int],
) -> Callable[[str], None]:
    return EndUserMemoryCountSync(
        counts=Neo4jMemoryNodeCount(lambda: runtime.neo4j.driver()),
        store=PostgresEndUserMemoryCount(session_factory),
        forget_candidates=RedisForgetCandidates(runtime.redis),
        memory_limit_resolver=memory_limit_resolver,
    )


def build_graph_write_wiring(
    runtime: JobsRuntime, shared: SharedDependencies
) -> GraphWriteWiring:
    return GraphWriteWiring(build_graph_write_dependencies(runtime, shared))


__all__ = [
    "GraphWriteDependencies",
    "GraphWriteWiring",
    "build_graph_write_dependencies",
    "build_graph_write_wiring",
]