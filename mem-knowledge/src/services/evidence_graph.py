"""Evidence Graph task services with short database sessions."""

from __future__ import annotations

import time
import uuid
from collections.abc import Callable
from typing import Any

from sqlalchemy import select, update

from ..integrations.model.chat import RedBearChatModel
from ..integrations.model.embedding import RedBearEmbeddings
from ..integrations.model.invoke_backend import ref_from_view
from ..integrations.model.views import is_qwen3_vl_embedding_view
from ..models.owned import ChunkCleanup, Document, Knowledge
from ..parser_configuration import to_runtime
from ..rag.knowledge_graph.config import (
    GraphDocumentDeletionPending,
    GraphPipeline,
    GraphPipelineConfigError,
    is_graph_enabled,
    resolve_graph_pipeline,
)
from ..rag.knowledge_graph.elasticsearch_store import (
    GraphElasticsearchStore,
    graph_index_name,
)
from ..rag.knowledge_graph.extraction_cache import GraphExtractionCache
from ..rag.knowledge_graph.extractor import LLMEntityRelationExtractor
from ..rag.knowledge_graph.index_pipeline import (
    GraphSourceSuperseded,
    GraphStageCallback,
    KnowledgeGraphIndexPipeline,
)
from ..rag.knowledge_graph.lock import create_knowledge_graph_lock
from ..rag.knowledge_graph.models import GraphTaskState
from ..rag.knowledge_graph.runtime import GraphRuntimeDisabled, snapshot_graph_runtime
from ..repositories.chunk_reads import read_source_chunks
from ..repositories.chunks import database_now, public_documents
from ..repositories.parser_configuration import knowledge_configuration
from .chunk_handoffs import acknowledge_handoff, graph_handoff_pending


def _canonical_uuid(value: object, field_name: str) -> str:
    try:
        return str(uuid.UUID(str(value)))
    except (AttributeError, TypeError, ValueError) as exc:
        raise GraphPipelineConfigError(f"invalid {field_name}") from exc


def load_graph_task_state(
    runtime: Any,
    knowledge_id: str,
    document_id: str | None = None,
    *,
    include_active_documents: bool = False,
) -> GraphTaskState:
    knowledge_uuid = uuid.UUID(_canonical_uuid(knowledge_id, "knowledge id"))
    document_uuid = (
        uuid.UUID(_canonical_uuid(document_id, "document id")) if document_id is not None else None
    )
    with runtime.database.sync_session() as session:
        knowledge = session.get(Knowledge, knowledge_uuid)
        if knowledge is None:
            raise GraphPipelineConfigError("knowledge does not exist")
        document_active: bool | None = None
        if document_uuid is not None:
            document = (
                session.execute(
                    select(Document).where(
                        Document.id == document_uuid,
                        Document.kb_id == knowledge_uuid,
                    )
                )
                .scalars()
                .first()
            )
            if document is not None and document.chunks_delete_requested_at is None:
                document_active = document.status == 1
        active_document_ids: tuple[str, ...] = ()
        if include_active_documents:
            active_document_ids = tuple(
                str(value)
                for value in session.execute(
                    select(Document.id)
                    .where(
                        Document.kb_id == knowledge_uuid,
                        Document.status == 1,
                        Document.chunk_num > 0,
                        *public_documents(),
                    )
                    .order_by(Document.id)
                )
                .scalars()
                .all()
            )
        parser_config = to_runtime(knowledge_configuration(knowledge))
        return GraphTaskState(
            knowledge_id=str(knowledge.id),
            workspace_id=str(knowledge.workspace_id),
            pipeline=resolve_graph_pipeline(parser_config),
            graph_enabled=is_graph_enabled(parser_config),
            document_active=document_active,
            active_document_ids=active_document_ids,
        )


async def _build_pipeline(
    runtime: Any,
    graph_runtime: Any,
    lock_guard: Any,
    stage_callback: GraphStageCallback | None = None,
    *,
    source_batch_id: str | None = None,
):
    client = await runtime.elasticsearch.client()
    redis = await runtime.redis.client()
    llm = RedBearChatModel.for_invoke_ref(
        ref_from_view(graph_runtime.llm, graph_runtime.llm.tenant_id),
        pool=runtime.model_runtime,
    )
    embedding = RedBearEmbeddings.for_invoke_ref(
        ref_from_view(graph_runtime.embedding, graph_runtime.embedding.tenant_id),
        pool=runtime.model_runtime,
        multimodal=is_qwen3_vl_embedding_view(graph_runtime.embedding),
    )
    extractor = LLMEntityRelationExtractor(
        llm,
        graph_runtime.entity_types,
        graph_runtime.scene_name,
    )
    async def load_chunks(kb_id, document_id):
        chunks = await read_source_chunks(
            runtime, kb_id, document_id, source_batch=source_batch_id,
        )
        # None 表示源仍在处理或已被取代，不能以空正文重建图谱。
        if chunks is None:
            raise GraphSourceSuperseded
        return [{"_source": chunk.model_dump(mode="json", exclude={"vector", "children"})}
                for chunk in chunks]

    async def validate_source(kb_id, document_id, original):
        if original != await load_chunks(kb_id, document_id):
            raise GraphSourceSuperseded

    return KnowledgeGraphIndexPipeline(
        store=GraphElasticsearchStore(client, source_loader=load_chunks),
        extractor=extractor,
        embedding=embedding,
        lock_guard=lock_guard,
        extraction_cache=GraphExtractionCache(redis),
        validate_source=validate_source,
        stage_callback=stage_callback,
    )


def execute_evidence_document(
    runtime: Any,
    state: GraphTaskState,
    document_id: str,
    lock_guard: Any,
    *,
    document_active: bool,
    stage_callback: GraphStageCallback | None = None,
    source_batch_id: str | None = None,
) -> None:
    graph_runtime = snapshot_graph_runtime(runtime, state.knowledge_id)

    async def run() -> None:
        pipeline = await _build_pipeline(
            runtime,
            graph_runtime,
            lock_guard,
            stage_callback,
            source_batch_id=source_batch_id,
        )
        await pipeline.sync_document(graph_runtime, document_id, document_active)

    runtime.run_async(run)


def execute_evidence_rebuild(
    runtime: Any,
    state: GraphTaskState,
    lock_guard: Any,
    stage_callback: GraphStageCallback | None = None,
) -> None:
    graph_runtime = snapshot_graph_runtime(runtime, state.knowledge_id)

    async def run() -> None:
        pipeline = await _build_pipeline(
            runtime,
            graph_runtime,
            lock_guard,
            stage_callback,
        )
        await pipeline.rebuild_knowledge(graph_runtime, state.active_document_ids)

    runtime.run_async(run)


def execute_evidence_clear(
    runtime: Any,
    state: GraphTaskState,
    lock_guard: Any,
) -> None:
    async def run() -> None:
        store = GraphElasticsearchStore(await runtime.elasticsearch.client())
        await store.clear_all_graph_documents(
            graph_index_name(state.workspace_id),
            state.knowledge_id,
            ensure_valid=lock_guard.ensure_valid,
        )

    runtime.run_async(run)


def process_evidence_document(
    runtime: Any,
    knowledge_id: str,
    document_id: str,
    *,
    document_deleted: bool = False,
    source_batch_id: str | None = None,
    on_lock_wait: Callable[[str, int], None] | None = None,
    on_stage: GraphStageCallback | None = None,
) -> dict[str, Any]:
    knowledge_id = _canonical_uuid(knowledge_id, "knowledge id")
    document_id = _canonical_uuid(document_id, "document id")
    state = load_graph_task_state(runtime, knowledge_id, document_id)
    if state.pipeline is not GraphPipeline.EVIDENCE:
        return {"status": "skipped", "reason": "pipeline_changed"}
    if not state.graph_enabled:
        return {"status": "skipped", "reason": "graph_disabled"}
    with create_knowledge_graph_lock(
        runtime,
        knowledge_id,
        on_wait=on_lock_wait,
    ) as lock_guard:
        lock_guard.ensure_valid()
        state = load_graph_task_state(runtime, knowledge_id, document_id)
        if state.pipeline is not GraphPipeline.EVIDENCE:
            return {"status": "skipped", "reason": "pipeline_changed"}
        if not state.graph_enabled:
            return {"status": "skipped", "reason": "graph_disabled"}
        if document_deleted and state.document_active is not None:
            raise GraphDocumentDeletionPending("document deletion has not been committed")
        if source_batch_id is not None and not graph_handoff_pending(
            runtime, knowledge_id, document_id, source_batch_id,
        ):
            return {"status": "skipped", "reason": "source_superseded"}
        try:
            execute_evidence_document(
                runtime,
                state,
                document_id,
                lock_guard,
                document_active=(False if document_deleted else bool(state.document_active)),
                stage_callback=on_stage,
                source_batch_id=source_batch_id,
            )
        except GraphSourceSuperseded:
            return {"status": "skipped", "reason": "source_superseded"}
        except GraphRuntimeDisabled:
            return {"status": "skipped", "reason": "graph_disabled"}
        lock_guard.ensure_valid()
        if source_batch_id is not None:
            acknowledge_handoff(runtime, uuid.UUID(document_id), source_batch_id, "graph")
        if document_deleted:
            # 仅在图谱写入、关系重算和刷新均成功后确认清理。重复交付幂等。
            with runtime.database.sync_session() as db, db.begin():
                db.execute(update(ChunkCleanup).where(
                    ChunkCleanup.document_id == uuid.UUID(document_id),
                    ChunkCleanup.knowledge_id == uuid.UUID(knowledge_id),
                    ChunkCleanup.completed_at.is_(None),
                    ChunkCleanup.graph_requested_at.is_not(None),
                ).values(graph_completed_at=database_now(), next_at=None))
        return {
            "status": "completed",
            "knowledge_id": knowledge_id,
            "document_id": document_id,
        }


def process_evidence_rebuild(
    runtime: Any,
    knowledge_id: str,
    *,
    on_lock_wait: Callable[[str, int], None] | None = None,
    on_stage: GraphStageCallback | None = None,
) -> dict[str, Any]:
    knowledge_id = _canonical_uuid(knowledge_id, "knowledge id")
    state = load_graph_task_state(runtime, knowledge_id)
    if state.pipeline is not GraphPipeline.EVIDENCE:
        return {"status": "skipped", "reason": "pipeline_changed"}
    if not state.graph_enabled:
        return {"status": "skipped", "reason": "graph_disabled"}
    with create_knowledge_graph_lock(
        runtime,
        knowledge_id,
        on_wait=on_lock_wait,
    ) as lock_guard:
        lock_guard.ensure_valid()
        state = load_graph_task_state(
            runtime,
            knowledge_id,
            include_active_documents=True,
        )
        if state.pipeline is not GraphPipeline.EVIDENCE:
            return {"status": "skipped", "reason": "pipeline_changed"}
        if not state.graph_enabled:
            return {"status": "skipped", "reason": "graph_disabled"}
        try:
            execute_evidence_rebuild(
                runtime,
                state,
                lock_guard,
                stage_callback=on_stage,
            )
        except GraphRuntimeDisabled:
            return {"status": "skipped", "reason": "graph_disabled"}
        lock_guard.ensure_valid()
        return {"status": "completed", "knowledge_id": knowledge_id}


def process_clear_graph(
    runtime: Any,
    knowledge_id: str,
    *,
    force: bool = False,
    on_lock_wait: Callable[[str, int], None] | None = None,
    on_stage: GraphStageCallback | None = None,
) -> dict[str, Any]:
    knowledge_id = _canonical_uuid(knowledge_id, "knowledge id")
    state = load_graph_task_state(runtime, knowledge_id)
    if state.graph_enabled and not force:
        return {"status": "skipped", "reason": "graph_reenabled"}
    with create_knowledge_graph_lock(
        runtime,
        knowledge_id,
        on_wait=on_lock_wait,
    ) as lock_guard:
        lock_guard.ensure_valid()
        state = load_graph_task_state(runtime, knowledge_id)
        if state.graph_enabled and not force:
            return {"status": "skipped", "reason": "graph_reenabled"}
        started_at = time.perf_counter()
        if on_stage is not None:
            on_stage("started", "clear_graph_documents", 0, {})
        try:
            execute_evidence_clear(runtime, state, lock_guard)
        finally:
            if on_stage is not None:
                on_stage(
                    "finished",
                    "clear_graph_documents",
                    int((time.perf_counter() - started_at) * 1000),
                    {},
                )
        lock_guard.ensure_valid()
        return {"status": "cleared", "knowledge_id": knowledge_id}


__all__ = [
    "GraphDocumentDeletionPending",
    "execute_evidence_clear",
    "execute_evidence_document",
    "execute_evidence_rebuild",
    "load_graph_task_state",
    "process_clear_graph",
    "process_evidence_document",
    "process_evidence_rebuild",
]
