"""Native asynchronous knowledge retrieval with legacy response semantics."""

from __future__ import annotations

import asyncio
import logging
import time
import uuid
from collections.abc import Sequence
from dataclasses import replace
from enum import Enum
from functools import partial
from typing import Any

from langchain_core.documents import Document as LangChainDocument
from redbear_model import (
    EmbeddingPurpose,
    EmbeddingRequest,
    ImageEmbeddingContent,
    MultimodalInputLimitError,
    RerankCandidateView,
    TextEmbeddingContent,
)

from ..api.dependencies import Principal
from ..api.schemas.chunk import ImageRetrievalQuery, RetrieveType
from ..api.schemas.knowledge_metadata import MetadataFilterMode
from ..api.schemas.knowledge_retrieval import (
    KnowledgeRetrievalRequest,
    KnowledgeRetrievalResult,
)
from ..api.schemas.rerank import RerankMode
from ..application.runtime import ProcessRuntime
from ..errors import KnowledgeError
from ..errors.mapping import map_multimodal_error, map_text_embedding_error
from ..integrations.model.chat import RedBearChatModel
from ..integrations.model.embedding import RedBearEmbeddings
from ..integrations.model.invoke_backend import ref_from_view
from ..integrations.model.rerank import RedBearRerank
from ..integrations.model.usage_context import bind_usage
from ..integrations.model.views import (
    is_qwen3_vl_embedding_view,
    is_qwen3_vl_rerank_view,
)
from ..rag.chunk.token_utils import num_tokens_from_string
from ..rag.knowledge_graph.config import GraphPipeline
from ..rag.metadata.auto_filter import generate_filter_groups
from ..rag.metadata.filter_engine import FilterCondition, FilterGroup
from ..rag.models.chunk import DocumentChunk, chunk_retrieval_content
from ..rag.models.retrieval_unit import RetrievalUnitKind
from ..rag.retrieval.async_elasticsearch import AsyncElasticSearchRetrieval
from ..rag.retrieval.candidates import (
    RetrievalChannel,
    candidate_from_chunk,
    collapse_ranked_candidates,
    deduplicate_candidates_first_win,
    has_unit_candidates,
    materialize_candidates,
    merge_candidates,
)
from ..rag.retrieval.elasticsearch_queries import (
    VectorQuery,
    build_full_text_query,
    full_text_hits_to_chunks,
    normalize_vector,
    vector_hits_to_chunks,
)
from ..rag.retrieval.graph_bridge import GraphRetrievalBridge
from ..rag.retrieval.models import (
    GraphRetrievalSnapshot,
    GraphTargetSnapshot,
    ModelRuntimeSnapshot,
    RerankPlan,
    RerankWeightsSnapshot,
    RetrievalCandidate,
    RetrievalPreparation,
    RetrievalSearchOptions,
    RetrievalTarget,
    RetrievalTimings,
    TargetRetrievalResult,
)
from ..rag.retrieval.rerank import ModelRerankResult, RerankEngine
from ..rag.retrieval.unit_collapse import (
    UnitCandidate,
    collapse_units_to_chunks,
    select_units_for_rerank,
)
from ..repositories.chunk_reads import (
    current_hit,
    ready_document_ids,
    resolve_references,
    return_reference,
    scoped_identity,
    visible_records,
)
from . import wiki_faq_retrieval
from .knowledge_retrieval_preparation import KnowledgeRetrievalPreparation
from .multimodal_image import resolve_storage_images_async, validate_image_data_uri
from .qa import retrieval as qa_retrieval

logger = logging.getLogger(__name__)
_SOURCE_INDEX = "_retrieval_source_index"
_MAX_RETRIEVAL_WORKERS = 3
_MAX_MULTIMODAL_RERANK_TEXT_VIEWS = 100
_MAX_MULTIMODAL_RERANK_IMAGE_VIEWS = 40
_UNIT_CONTENT = "_unit_content"
_UNIT_METADATA_KEYS = (
    "_pg_revision", "_index_revision", _UNIT_CONTENT, "_unit_id", "_unit_kind", "_chunk_id",
    "_return_chunk_id", "_asset_file_id",
)


def _record_elapsed(
    timings: RetrievalTimings | None,
    field: str,
    started_at: float,
) -> None:
    if timings is None:
        return
    elapsed_ms = max(0, int((time.perf_counter() - started_at) * 1000))
    setattr(timings, field, getattr(timings, field) + elapsed_ms)


async def _embed_text_query(embedding: Any, query: str) -> list[float]:
    """Apply the same provider error contract to every text-query embedding path."""
    try:
        result = await embedding.aembed_query(query)
    except Exception as exc:
        mapped = map_text_embedding_error(exc)
        if mapped is None or mapped is exc:
            raise
        raise mapped from exc
    return normalize_vector(result)


class _TimedElasticSearchRetrieval(AsyncElasticSearchRetrieval):
    """Record oracle-compatible phases without owning another ES client."""

    def __init__(
        self,
        client: Any,
        timings: RetrievalTimings | None,
        *,
        track_parent_matches: bool = False,
        runtime: ProcessRuntime | None = None,
    ) -> None:
        self._timings = timings
        self._runtime = runtime
        super().__init__(
            client, track_parent_matches=track_parent_matches,
            vector_policy=runtime.elasticsearch.vector_search if runtime is not None else None,
        )

    async def search_by_vector(
        self,
        embedding: Any,
        query: str,
        options: RetrievalSearchOptions,
    ) -> list[DocumentChunk]:
        embedding_started_at = time.perf_counter()
        try:
            vector = await _embed_text_query(embedding, query)
        finally:
            _record_elapsed(self._timings, "embedding_ms", embedding_started_at)
        return await self.search_by_query_vector(vector, options)

    async def search_by_query_vector(
        self,
        query_vector: Sequence[float],
        options: RetrievalSearchOptions,
    ) -> list[DocumentChunk]:
        if options.indices.startswith("wiki_faq_"):
            return await super().search_by_query_vector(query_vector, options)
        search = await self._vector_query(query_vector, options)
        return await self._ranked_hits(
            options, search, partial(vector_hits_to_chunks, divisor=search.divisor), "es_vector_ms",
        )

    async def search_by_full_text(
        self, query: str, options: RetrievalSearchOptions,
    ) -> list[DocumentChunk]:
        search = build_full_text_query(
            query, options.file_names_filter, options.document_ids_include,
        )
        return await self._ranked_hits(
            options, search, full_text_hits_to_chunks, "es_fulltext_ms",
        )

    async def _ranked_hits(self, options, search, to_chunks, timing):
        limit = options.top_k
        kb = uuid.UUID(options.indices.removeprefix("vector_index_").split("_node", 1)[0])
        started_at = time.perf_counter()
        try:
            while True:
                response = await self._search_page(options.indices, limit, search)
                hits = response["hits"]["hits"]
                dedup = {}
                for hit in hits:
                    src = hit["_source"]
                    metadata = src.get("metadata") or {}
                    key = (metadata.get("document_id"), metadata.get("doc_id"))
                    if key not in dedup or src.get("content_revision", -1) > dedup[key][0]:
                        dedup[key] = (src.get("content_revision", -1), hit)
                representatives = sorted(
                    (item[1] for item in dedup.values()),
                    key=lambda hit: float(hit.get("_score") or 0), reverse=True,
                )
                payload = {"hits": {**response["hits"], "hits": representatives}}
                chunks = to_chunks(payload, options.score_threshold)
                if self._runtime is not None:
                    records = await visible_records(self._runtime, {
                        key for chunk in chunks if (key := scoped_identity(chunk, kb)) is not None
                    })
                    chunks = [chunk for chunk in chunks if current_hit(chunk, kb, records)]
                result = await self.resolve_parent_chunks(chunks, options.indices)
                if (
                    len(result) >= options.top_k or len(hits) < limit or limit >= 10_000
                    or (
                        isinstance(search, VectorQuery) and options.score_threshold is not None
                        and hits
                        and float(hits[-1]["_score"]) / search.divisor <= options.score_threshold
                    )
                ):
                    return result[:options.top_k]
                # 过渡期的重复投影、父子归并或刚变化的文档会减少有效结果。
                limit = min(10_000, max(limit * 2, limit + 1))
        finally:
            _record_elapsed(self._timings, timing, started_at)

    async def resolve_parent_chunks(
        self, chunks: list[DocumentChunk], index: str,
    ) -> list[DocumentChunk]:
        if self._runtime is None:
            return await super().resolve_parent_chunks(chunks, index)
        def remember(key, child):
            if self._track_parent_matches and (child_id := child.metadata.get("doc_id")):
                ref = (index, str(key[1]), key[2])
                self._parent_matches.setdefault(ref, set()).add(str(child_id))

        return await resolve_references(self._runtime, chunks, remember)

    async def filter_current_units(self, units, index):
        if self._runtime is None or not units:
            return units
        kb = uuid.UUID(index.removeprefix("vector_index_").split("_node", 1)[0])
        keys = {scoped_identity(unit.chunk, kb, unit.chunk_id) for unit in units}
        records = await visible_records(self._runtime, keys - {None})
        return [
            unit for unit in units
            if (stored := records.get(scoped_identity(unit.chunk, kb, unit.chunk_id)))
            and stored.metadata["_pg_revision"] == max(0, unit.content_revision)
        ]


class KnowledgeRetrievalService:
    @classmethod
    @bind_usage("rag_service", "principal.workspace_id", only_if_unbound=True)
    async def retrieve_async(
        cls,
        runtime: ProcessRuntime,
        request: KnowledgeRetrievalRequest,
        principal: Principal,
    ) -> KnowledgeRetrievalResult:
        wiki_faq_retrieval.validate_request(request)
        image_query = cls._validated_image_query(request)
        log_id = cls._new_retrieval_log_id()
        started_at = time.perf_counter()
        timings = RetrievalTimings()
        logger.info(
            "[Retrieval] start %s",
            cls._format_log_fields(
                cls._build_retrieval_start_log_fields(
                    log_id,
                    request,
                    principal,
                    timings,
                )
            ),
        )
        snapshot_started_at = time.perf_counter()
        async with runtime.database.async_session() as db:
            preparation = await KnowledgeRetrievalPreparation.prepare_with_db(
                db,
                request,
                principal,
            )
        cls._record_timing(timings, "db_snapshot_ms", snapshot_started_at)
        if not preparation.targets:
            return cls._finish_empty(log_id, started_at, "no_targets", timings)
        cls._validate_image_targets(preparation, image_query)

        metadata_started_at = time.perf_counter()
        filter_groups = await cls._build_metadata_filter_groups(
            runtime,
            request,
            preparation,
        )
        cls._record_timing(timings, "metadata_llm_ms", metadata_started_at)
        metadata_query_started_at = time.perf_counter()
        async with runtime.database.async_session() as db:
            document_ids = await KnowledgeRetrievalPreparation.resolve_metadata_document_ids(
                db,
                preparation,
                filter_groups,
            )
        cls._record_timing(timings, "metadata_query_ms", metadata_query_started_at)
        cls._log_metadata_filter(
            log_id,
            request,
            preparation,
            filter_groups,
            document_ids,
        )
        if document_ids == []:
            return cls._finish_empty(
                log_id,
                started_at,
                "metadata_filter_empty",
                timings,
            )

        client = await runtime.elasticsearch.client()
        store = _TimedElasticSearchRetrieval(
            client,
            timings,
            runtime=runtime,
            track_parent_matches=bool(
                preparation.global_rerank and preparation.global_rerank.recompute_keywords
            ),
        )
        retrieval_result = await cls._retrieve_prepared(
            runtime,
            client,
            store,
            request,
            preparation,
            document_ids,
            principal=principal,
            image_query=image_query,
            timings=timings,
            log_id=log_id,
        )
        chunks = cls._include_document_ids(retrieval_result.chunks, document_ids)
        chunks = await qa_retrieval.hydrate(
            runtime,
            request,
            principal,
            preparation.targets,
            chunks,
        )
        graph_context_chunks = cls._build_graph_context_chunks(
            retrieval_result.entities,
            retrieval_result.relationships,
        )
        chunks = graph_context_chunks + chunks
        logger.info(
            "[Retrieval] finish %s",
            cls._format_log_fields(
                {
                    "id": log_id,
                    "reason": "ok",
                    "target_count": len(preparation.targets),
                    "document_filter_count": len(document_ids or []),
                    "graph_context_count": len(graph_context_chunks),
                    "final_count": len(chunks),
                    "elapsed_ms": cls._elapsed_ms(started_at),
                    "async_mode": "native",
                }
                | timings.as_log_fields()
            ),
        )
        return KnowledgeRetrievalResult(chunks=chunks)

    @classmethod
    async def _retrieve_prepared(
        cls,
        runtime: ProcessRuntime,
        client: Any,
        store: AsyncElasticSearchRetrieval,
        request: KnowledgeRetrievalRequest,
        preparation: RetrievalPreparation,
        document_ids: list[str] | None,
        *,
        principal: Principal,
        image_query: ImageEmbeddingContent | None = None,
        timings: RetrievalTimings | None = None,
        log_id: str | None = None,
    ) -> KnowledgeRetrievalResult:
        targets = preparation.targets
        if not targets:
            return KnowledgeRetrievalResult()

        graph_targets = (
            {target.knowledge_id: target for target in preparation.graph.targets}
            if preparation.graph is not None
            else {}
        )
        semaphore = asyncio.Semaphore(min(len(targets), _MAX_RETRIEVAL_WORKERS))
        logger.info(
            "[Retrieval] targets %s",
            cls._format_log_fields(
                {
                    "id": log_id or "unknown",
                    "target_count": len(targets),
                    "max_workers": min(len(targets), _MAX_RETRIEVAL_WORKERS),
                    "target_kbs": cls._compact_ids(
                        [target.knowledge_id for target in targets]
                    ),
                    "async_mode": "native",
                }
                | cls._timing_log_fields(timings)
            ),
        )

        async def retrieve_one(
            index: int,
            target: RetrievalTarget,
        ) -> tuple[int, TargetRetrievalResult]:
            async with semaphore:
                if target.qa is not None:
                    return index, await qa_retrieval.search(
                        runtime,
                        client,
                        target,
                        request,
                        partial(cls._rerank_with_shared_model, runtime),
                    )
                eligible = document_ids
                if target.faq is None:
                    eligible = await ready_document_ids(
                        runtime, target.knowledge_id, document_ids, request.file_names_filter
                    )
                    if not eligible:
                        return index, TargetRetrievalResult(candidates=())
                result = await cls._retrieve_target(
                    runtime,
                    client,
                    store,
                    request,
                    target,
                    eligible,
                    graph_target=graph_targets.get(target.knowledge_id),
                    use_request_reranker=(
                        request.rerank_id is not None
                        and len(targets) == 1
                        and target.params.retrieve_type is RetrieveType.HYBRID
                    ),
                    request_reranker=preparation.request_reranker,
                    global_rerank=preparation.global_rerank,
                    image_query=image_query,
                    timings=timings,
                    log_id=log_id,
                )
                result = await cls._complete_weighted_target_scores(
                    runtime, store, request, target, result, eligible,
                    global_rerank=preparation.global_rerank, timings=timings,
                )
                if target.faq is None:
                    scope = {scoped_identity(candidate.chunk, target.knowledge_id)
                             for candidate in result.candidates}
                    records = await visible_records(runtime, scope - {None})
                    result = replace(result, candidates=tuple(
                        candidate for candidate in result.candidates
                        if current_hit(candidate.chunk, target.knowledge_id, records)
                    ))
                return index, result

        tasks = [
            asyncio.create_task(retrieve_one(index, target))
            for index, target in enumerate(targets)
        ]
        try:
            retrieved = await asyncio.gather(*tasks)
        except BaseException:
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)
            raise

        faq_groups = [
            (targets[index].faq, [candidate.chunk for candidate in result.candidates])
            for index, result in retrieved
            if targets[index].faq is not None
        ]
        faq_chunks = (
            await wiki_faq_retrieval.hydrate_results(runtime, request, principal, faq_groups)
            if faq_groups
            else {}
        )

        candidates_by_index: list[list[RetrievalCandidate]] = [[] for _ in targets]
        entities: list[Any] = []
        relationships: list[Any] = []
        for index, result in retrieved:
            target = targets[index]
            candidates_by_index[index] = (
                [
                    candidate_from_chunk(
                        chunk,
                        target.knowledge_id,
                        RetrievalChannel.SEMANTIC,
                        position,
                    )
                    for position, chunk in enumerate(faq_chunks.get(target.knowledge_id, []))
                ]
                if target.faq is not None
                else list(result.candidates)
            )
            entities.extend(result.entities)
            relationships.extend(result.relationships)

        evidence_graph_only = (
            preparation.graph is not None
            and preparation.graph.pipeline is GraphPipeline.EVIDENCE
            and all(target.params.retrieve_type is RetrieveType.Graph for target in targets)
        )
        candidates = (
            cls._round_robin_chunk_groups(candidates_by_index)
            if evidence_graph_only
            else [candidate for group in candidates_by_index for candidate in group]
        )
        candidates = [
            replace(candidate, arrival_index=index)
            for index, candidate in enumerate(candidates)
        ]
        chunks = await cls._finalize_retrieval_chunks(
            runtime,
            request,
            preparation,
            candidates,
            store=store,
            image_query=image_query,
            timings=timings,
            log_id=log_id,
        )
        entities = cls._deduplicate_graph_items(entities, "entity_key")
        relationships = cls._deduplicate_graph_items(relationships, "relation_key")
        entities = cls._filter_graph_items_by_chunk_paths(
            entities,
            chunks,
            "entity_key",
            "entity",
        )
        relationships = cls._filter_graph_items_by_chunk_paths(
            relationships,
            chunks,
            "relation_key",
            "relation",
        )
        if not cls._preserves_evidence_graph_context(preparation):
            entities = []
            relationships = []
        return KnowledgeRetrievalResult(
            chunks=chunks,
            entities=entities,
            relationships=relationships,
        )

    @classmethod
    async def _retrieve_target(
        cls,
        runtime: ProcessRuntime,
        client: Any,
        store: AsyncElasticSearchRetrieval,
        request: KnowledgeRetrievalRequest,
        target: RetrievalTarget,
        document_ids: list[str] | None,
        *,
        graph_target: GraphTargetSnapshot | None,
        use_request_reranker: bool = False,
        request_reranker: ModelRuntimeSnapshot | None = None,
        global_rerank: RerankPlan | None = None,
        image_query: ImageEmbeddingContent | None = None,
        timings: RetrievalTimings | None = None,
        log_id: str | None = None,
    ) -> TargetRetrievalResult:
        started_at = time.perf_counter()
        params = target.params
        target_type = params.retrieve_type
        text_query = request.query_text
        if target.faq is not None:
            chunks = await wiki_faq_retrieval.search_target(
                runtime,
                client,
                store,
                request,
                target.faq,
            )
            cls._log_target_done(
                target,
                len(chunks),
                0,
                len(chunks),
                len(chunks),
                started_at,
                timings=timings,
            )
            return TargetRetrievalResult(
                candidates=tuple(
                    candidate_from_chunk(
                        chunk, target.knowledge_id, RetrievalChannel.SEMANTIC, index
                    )
                    for index, chunk in enumerate(chunks)
                )
            )
        if target_type is RetrieveType.Graph:
            if graph_target is None:
                cls._log_target_done(
                    target,
                    0,
                    0,
                    0,
                    0,
                    started_at,
                    timings=timings,
                )
                return TargetRetrievalResult(candidates=())
            result = await cls._retrieve_evidence_graph_target(
                runtime,
                client,
                request,
                target,
                graph_target,
                document_ids,
                timings=timings,
                log_id=log_id,
            )
            cls._log_target_done(
                target,
                0,
                0,
                len(result.chunks),
                len(result.chunks),
                started_at,
                timings=timings,
            )
            return TargetRetrievalResult(
                candidates=tuple(
                    candidate_from_chunk(
                        chunk,
                        target.knowledge_id,
                        RetrievalChannel.GRAPH,
                        index,
                    )
                    for index, chunk in enumerate(result.chunks)
                ),
                entities=tuple(result.entities),
                relationships=tuple(result.relationships),
            )

        full_text_options = cls._search_options(
            request,
            target,
            document_ids,
            params.top_k if target_type is RetrieveType.PARTICIPLE else params.top_n,
            None if target_type is RetrieveType.PARTICIPLE else params.similarity_threshold,
        )
        if target_type is RetrieveType.PARTICIPLE:
            if text_query is None:
                raise KnowledgeError.from_code(
                    "KB_IMAGE_PARTICIPLE_UNSUPPORTED",
                )
            if is_qwen3_vl_embedding_view(target.embedding):
                # Multimodal KB stores units: full-text hits text units only,
                # then collapse back to chunks (single-channel, no rerank).
                unit_candidates = await store.search_units_full_text(
                    text_query,
                    full_text_options,
                )
                if global_rerank is not None and global_rerank.mode is RerankMode.WEIGHTED_SCORE:
                    chunks = [cls._unit_to_chunk(candidate) for candidate in unit_candidates]
                else:
                    chunks = collapse_units_to_chunks(unit_candidates)
                    chunks = await store.resolve_parent_chunks(chunks, target.index_name)
            else:
                chunks = await store.search_by_full_text(text_query, full_text_options)
            cls._log_target_done(
                target,
                0,
                len(chunks),
                len(chunks),
                len(chunks),
                started_at,
                timings=timings,
            )
            return TargetRetrievalResult(
                candidates=tuple(
                    candidate_from_chunk(
                        chunk,
                        target.knowledge_id,
                        RetrievalChannel.PARTICIPLE,
                        index,
                    )
                    for index, chunk in enumerate(chunks)
                )
            )

        embedding = RedBearEmbeddings.for_invoke_ref(
            ref_from_view(
                target.embedding,
                target.embedding.tenant_id,
                workspace_id=target.workspace_id,
            ),
            pool=runtime.model_runtime,
            multimodal=is_qwen3_vl_embedding_view(target.embedding),
        )
        vector_options = cls._search_options(
            request,
            target,
            document_ids,
            params.top_k if target_type is RetrieveType.SEMANTIC else params.top_n,
            params.vector_similarity_weight,
        )
        if target_type is RetrieveType.SEMANTIC:
            if image_query is not None:
                query_vector = await cls._embed_image_query(
                    embedding,
                    image_query,
                    timings,
                )
                if is_qwen3_vl_embedding_view(target.embedding):
                    unit_candidates = await store.search_units_by_vector(
                        query_vector,
                        vector_options,
                    )
                    chunks = [cls._unit_to_chunk(candidate) for candidate in unit_candidates]
                else:
                    chunks = await store.search_by_query_vector(
                        query_vector,
                        vector_options,
                    )
            else:
                if text_query is None:
                    raise KnowledgeError.from_code(
                        "KB_RETRIEVAL_TEXT_QUERY_REQUIRED",
                    )
                if is_qwen3_vl_embedding_view(target.embedding):
                    # Keep unit identity for any subsequent global ranking stage.
                    query_vector = await _embed_text_query(embedding, text_query)
                    unit_candidates = await store.search_units_by_vector(
                        query_vector,
                        vector_options,
                    )
                    chunks = [cls._unit_to_chunk(candidate) for candidate in unit_candidates]
                else:
                    chunks = await store.search_by_vector(embedding, text_query, vector_options)
            cls._log_target_done(
                target,
                len(chunks),
                0,
                len(chunks),
                len(chunks),
                started_at,
                timings=timings,
            )
            return TargetRetrievalResult(
                candidates=tuple(
                    candidate_from_chunk(
                        chunk,
                        target.knowledge_id,
                        RetrievalChannel.SEMANTIC,
                        index,
                    )
                    for index, chunk in enumerate(chunks)
                )
            )

        weighted_semantics = bool(
            global_rerank
            and global_rerank.recompute_keywords
            and global_rerank.weights.semantic_weight > 0
        )
        query_vector: list[float] | None = None
        if image_query is not None:
            query_vector = await cls._embed_image_query(
                embedding,
                image_query,
                timings,
            )
            if is_qwen3_vl_embedding_view(target.embedding):
                unit_candidates = await store.search_units_by_vector(
                    query_vector,
                    vector_options,
                )
                vector_chunks = [
                    cls._unit_to_chunk(uc) for uc in unit_candidates
                ]
            else:
                vector_chunks = await store.search_by_query_vector(
                    query_vector,
                    vector_options,
                )
            text_chunks = []
            graph_result = KnowledgeRetrievalResult()
            active_tasks = []
        else:
            if text_query is None:
                raise KnowledgeError.from_code(
                    "KB_RETRIEVAL_TEXT_QUERY_REQUIRED",
                )
            multimodal_kb = is_qwen3_vl_embedding_view(target.embedding)

            async def search_vector() -> list[DocumentChunk] | list[UnitCandidate]:
                nonlocal query_vector
                if not weighted_semantics:
                    if multimodal_kb:
                        return await cls._search_units_by_text(
                            embedding, store, text_query, vector_options
                        )
                    return await store.search_by_vector(embedding, text_query, vector_options)
                embedding_started_at = time.perf_counter()
                try:
                    query_vector = await _embed_text_query(embedding, text_query)
                finally:
                    cls._record_timing(timings, "embedding_ms", embedding_started_at)
                if multimodal_kb:
                    return await store.search_units_by_vector(query_vector, vector_options)
                return await store.search_by_query_vector(query_vector, vector_options)

            vector_task = asyncio.create_task(search_vector())
            text_task = asyncio.create_task(
                store.search_units_full_text(text_query, full_text_options)
                if multimodal_kb
                else store.search_by_full_text(text_query, full_text_options)
            )
            graph_task = (
                asyncio.create_task(
                    cls._retrieve_evidence_graph_channel(
                        runtime,
                        client,
                        request,
                        target,
                        graph_target,
                        document_ids,
                        timings=timings,
                        log_id=log_id,
                    )
                )
                if (
                    params.enable_graph_retrieval
                    and graph_target is not None
                    and graph_target.pipeline is GraphPipeline.EVIDENCE
                )
                else None
            )
            active_tasks = [vector_task, text_task]
            if graph_task is not None:
                active_tasks.append(graph_task)
            try:
                gathered = await asyncio.gather(*active_tasks)
            except BaseException:
                for task in active_tasks:
                    task.cancel()
                await asyncio.gather(*active_tasks, return_exceptions=True)
                raise

            vector_chunks = gathered[0]
            text_chunks = gathered[1]
            if multimodal_kb:
                vector_chunks = [cls._unit_to_chunk(uc) for uc in vector_chunks]
                text_chunks = [cls._unit_to_chunk(uc) for uc in text_chunks]
            graph_result = (
                gathered[2] if graph_task is not None else KnowledgeRetrievalResult()
            )
        semantic_candidates = [
            candidate_from_chunk(
                chunk,
                target.knowledge_id,
                RetrievalChannel.SEMANTIC,
                index,
            )
            for index, chunk in enumerate(vector_chunks)
        ]
        participle_offset = len(semantic_candidates)
        participle_candidates = [
            candidate_from_chunk(
                chunk,
                target.knowledge_id,
                RetrievalChannel.PARTICIPLE,
                participle_offset + index,
            )
            for index, chunk in enumerate(text_chunks)
        ]
        graph_offset = participle_offset + len(participle_candidates)
        graph_candidates = [
            candidate_from_chunk(
                chunk,
                target.knowledge_id,
                RetrievalChannel.GRAPH,
                graph_offset + index,
            )
            for index, chunk in enumerate(graph_result.chunks)
        ]
        candidates = merge_candidates(
            [*semantic_candidates, *participle_candidates, *graph_candidates]
        )
        local_plan = params.local_rerank
        if local_plan is None:
            reranker = request_reranker if use_request_reranker else target.reranker
            local_plan = RerankPlan(
                mode=RerankMode.RERANKING_MODEL,
                weights=RerankWeightsSnapshot(0.7, 0.3),
                model=reranker,
                compatibility_fallback=True,
            )
        candidates_to_rank = cls._seed_model_fallback_scores(candidates, local_plan)
        local_rerank_started_at = time.perf_counter()
        try:
            ranked = await RerankEngine(
                model_ranker=partial(cls._rerank_with_shared_model, runtime)
            ).rank(
                query=image_query if image_query is not None else (text_query or ""),
                candidates=candidates_to_rank,
                plan=local_plan,
                top_k=params.top_k,
                score_threshold=params.rerank_score_threshold,
            )
        finally:
            cls._record_timing(timings, "local_rerank_ms", local_rerank_started_at)
        cls._log_target_done(
            target,
            len(vector_chunks),
            len(text_chunks),
            len(candidates),
            len(ranked),
            started_at,
            local_rerank=True,
            timings=timings,
        )
        return TargetRetrievalResult(
            candidates=tuple(ranked),
            entities=tuple(graph_result.entities),
            relationships=tuple(graph_result.relationships),
            query_vector=tuple(query_vector) if query_vector is not None else None,
        )

    @classmethod
    async def _complete_weighted_target_scores(
        cls,
        runtime: ProcessRuntime,
        store: AsyncElasticSearchRetrieval,
        request: KnowledgeRetrievalRequest,
        target: RetrievalTarget,
        result: TargetRetrievalResult,
        document_ids: list[str] | None,
        *,
        global_rerank: RerankPlan | None,
        timings: RetrievalTimings | None = None,
    ) -> TargetRetrievalResult:
        """Complete selected candidates after every local retrieval path."""
        if (
            global_rerank is None
            or global_rerank.mode is not RerankMode.WEIGHTED_SCORE
            or global_rerank.weights.semantic_weight == 0
        ):
            return result
        missing = [c for c in result.candidates if c.semantic_score is None]
        if not missing:
            return result
        query = request.query_text
        if query is None:
            raise KnowledgeError.from_code(
                "KB_VALIDATION_ERROR", "Weighted scoring requires a text query"
            )
        vector = result.query_vector
        if vector is None:
            started_at = time.perf_counter()
            try:
                embedding = RedBearEmbeddings.for_invoke_ref(
                    ref_from_view(
                        target.embedding,
                        target.embedding.tenant_id,
                        workspace_id=target.workspace_id,
                    ),
                    pool=runtime.model_runtime,
                    multimodal=is_qwen3_vl_embedding_view(target.embedding),
                )
                vector = tuple(await _embed_text_query(embedding, query))
            finally:
                cls._record_timing(timings, "embedding_ms", started_at)
        multimodal = is_qwen3_vl_embedding_view(target.embedding)

        def score_key(candidate: RetrievalCandidate) -> tuple[str, str | tuple[str, str]]:
            metadata = candidate.chunk.metadata or {}
            unit_id = metadata.get("_unit_id") if multimodal else None
            if unit_id:
                return "unit", str(unit_id)
            chunk_id = metadata.get("_chunk_id") if multimodal else None
            return "chunk", (str(metadata.get("document_id") or ""),
                             str(chunk_id or metadata.get("doc_id") or ""))

        scores: dict[tuple[str, str | tuple[str, str]], float] = {}
        options = cls._search_options(request, target, document_ids, len(missing), None)
        started_at = time.perf_counter()
        try:
            for kind in ("unit", "chunk"):
                group = [c for c in missing if score_key(c)[0] == kind]
                if not group:
                    continue
                if kind == "unit":
                    scorer = store.score_units_by_vector
                elif multimodal:
                    scorer = store.score_chunk_units_by_vector
                else:
                    scorer = store.score_candidates_by_vector
                values = await scorer(vector, [c.chunk for c in group], options)
                scores.update({score_key(c): values.get(score_key(c)[1], 0.0) for c in group})
        finally:
            cls._record_timing(timings, "es_vector_ms", started_at)
        return replace(result, candidates=tuple(
            replace(c, semantic_score=scores[score_key(c)])
            if c.semantic_score is None else c
            for c in result.candidates
        ))

    @classmethod
    async def _embed_image_query(
        cls,
        embedding: RedBearEmbeddings,
        image_query: ImageEmbeddingContent,
        timings: RetrievalTimings | None,
    ) -> tuple[float, ...]:
        embedding_started_at = time.perf_counter()
        try:
            result = await embedding.aembed_contents(
                EmbeddingRequest(
                    purpose=EmbeddingPurpose.RETRIEVAL,
                    contents=(image_query,),
                )
            )
        except asyncio.CancelledError:
            raise
        except MultimodalInputLimitError as exc:
            raise map_multimodal_error(exc, operation="embedding") from exc
        except Exception as exc:
            raise map_multimodal_error(exc, operation="embedding") from exc
        finally:
            cls._record_timing(timings, "embedding_ms", embedding_started_at)
        logger.info(
            "[Retrieval] image_embedding query_modality=image dimension=%s "
            "image_tokens=%s duration_ms=%s",
            result.dimension,
            result.usage.get("image_tokens", 0),
            cls._elapsed_ms(embedding_started_at),
        )
        return result.vector

    @classmethod
    async def _retrieve_evidence_graph_target(
        cls,
        runtime: ProcessRuntime,
        client: Any,
        request: KnowledgeRetrievalRequest,
        target: RetrievalTarget,
        graph_target: GraphTargetSnapshot,
        document_ids: list[str] | None,
        *,
        timings: RetrievalTimings | None = None,
        log_id: str | None = None,
    ) -> KnowledgeRetrievalResult:
        return await cls._retrieve_evidence_graph_channel(
            runtime,
            client,
            request,
            target,
            graph_target,
            document_ids,
            timings=timings,
            log_id=log_id,
        )

    @classmethod
    async def _retrieve_evidence_graph_channel(
        cls,
        runtime: ProcessRuntime,
        client: Any,
        request: KnowledgeRetrievalRequest,
        target: RetrievalTarget,
        graph_target: GraphTargetSnapshot,
        document_ids: list[str] | None,
        *,
        timings: RetrievalTimings | None = None,
        log_id: str | None = None,
    ) -> KnowledgeRetrievalResult:
        if graph_target.knowledge_id != target.knowledge_id:
            raise ValueError("graph target does not match retrieval target")

        started_at = time.perf_counter()
        try:
            chunks, entities, relationships = await GraphRetrievalBridge.retrieve(
                runtime,
                client,
                GraphRetrievalSnapshot(
                    query=request.query_text or "",
                    pipeline=graph_target.pipeline,
                    targets=(graph_target,),
                    timings=timings,
                ),
                top_k=target.params.top_k,
                allowed_document_ids=(
                    tuple(document_ids) if document_ids is not None else None
                ),
                file_names=tuple(request.file_names_filter),
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            stage = "timeout" if isinstance(exc, TimeoutError) else "pipeline"
            logger.warning(
                "[Retrieval] graph_target_failed id=%s kb_id=%s stage=%s "
                "error_type=%s elapsed_ms=%d",
                log_id or "unknown",
                cls._compact_id(target.knowledge_id),
                stage,
                type(exc).__name__,
                cls._elapsed_ms(started_at),
            )
            return KnowledgeRetrievalResult()
        finally:
            cls._record_timing(timings, "graph_ms", started_at)
        return KnowledgeRetrievalResult(
            chunks=chunks,
            entities=entities,
            relationships=relationships,
        )

    @classmethod
    async def _finalize_retrieval_chunks(
        cls,
        runtime: ProcessRuntime,
        request: KnowledgeRetrievalRequest,
        preparation: RetrievalPreparation,
        candidates: Sequence[RetrievalCandidate],
        *,
        store: AsyncElasticSearchRetrieval | None = None,
        image_query: ImageEmbeddingContent | None = None,
        timings: RetrievalTimings | None = None,
        log_id: str | None = None,
    ) -> list[DocumentChunk]:
        candidates_count = len(candidates)
        ordered_candidates = [
            replace(candidate, arrival_index=index)
            for index, candidate in enumerate(candidates)
        ]
        unique_candidates = deduplicate_candidates_first_win(ordered_candidates)
        if not unique_candidates:
            cls._log_finalize(
                log_id,
                candidates_count,
                0,
                False,
                None,
                0,
                timings,
            )
            return []

        targets = preparation.targets
        needs_global_rerank = len(targets) > 1
        if needs_global_rerank:
            global_rerank_started_at = time.perf_counter()
            try:
                global_plan = preparation.global_rerank
                if global_plan is None:
                    reranker = (
                        preparation.request_reranker
                        if request.rerank_id is not None
                        else targets[0].reranker
                    )
                    global_plan = RerankPlan(
                        mode=RerankMode.RERANKING_MODEL,
                        weights=RerankWeightsSnapshot(0.7, 0.3),
                        model=reranker,
                        compatibility_fallback=True,
                    )
                threshold = cls._resolve_rerank_score_threshold(request)
                ranked = await RerankEngine(
                    model_ranker=partial(cls._rerank_with_shared_model, runtime)
                ).rank(
                    query=(
                        image_query
                        if image_query is not None
                        else (request.query_text or "")
                    ),
                    candidates=cls._seed_model_fallback_scores(
                        unique_candidates,
                        global_plan,
                    ),
                    plan=global_plan,
                    top_k=request.top_k,
                    score_threshold=threshold,
                )
            finally:
                cls._record_timing(
                    timings,
                    "global_rerank_ms",
                    global_rerank_started_at,
                )
        else:
            threshold = None
            ranked = sorted(
                unique_candidates,
                key=cls._candidate_score,
                reverse=True,
            )
        # FAQ 保留原有的库级召回上限与请求级最终上限。
        top_k = (
            targets[0].params.top_k
            if len(targets) == 1
            and targets[0].params.retrieve_type not in {RetrieveType.HYBRID, RetrieveType.WIKI_FAQ}
            else request.top_k
        )
        if has_unit_candidates(ranked):
            ranked = collapse_ranked_candidates(ranked)
        result_candidates = ranked[:top_k]
        result = materialize_candidates(result_candidates)
        if store is not None:
            result = await cls._resolve_final_parent_chunks(
                store, result_candidates, result, targets,
            )
        for chunk in result:
            for key in _UNIT_METADATA_KEYS:
                chunk.metadata.pop(key, None)
        cls._log_finalize(
            log_id,
            candidates_count,
            len(unique_candidates),
            needs_global_rerank,
            threshold,
            len(result),
            timings,
        )
        return result

    @staticmethod
    def _search_options(
        request: KnowledgeRetrievalRequest,
        target: RetrievalTarget,
        document_ids: list[str] | None,
        top_k: int,
        threshold: float | None,
    ) -> RetrievalSearchOptions:
        return RetrievalSearchOptions(
            indices=target.index_name,
            top_k=top_k,
            score_threshold=threshold,
            # 文档改名后 ES 的历史文件名可能已经过期。使用按当前名称筛出的文档 ID。
            file_names_filter=() if document_ids is not None else tuple(request.file_names_filter),
            document_ids_include=(
                tuple(document_ids) if document_ids is not None else None
            ),
            knn_num_candidates=None,
        )

    @classmethod
    async def _rerank_with_shared_model(
        cls,
        runtime: ProcessRuntime,
        snapshot: ModelRuntimeSnapshot,
        query: str | ImageEmbeddingContent,
        chunks: Sequence[DocumentChunk],
        top_k: int,
    ) -> ModelRerankResult:
        if top_k <= 0 or not chunks:
            return ModelRerankResult(chunks=(), used_fallback=False)
        if isinstance(query, ImageEmbeddingContent) or is_qwen3_vl_rerank_view(
            snapshot
        ):
            unit_candidates = cls._chunks_to_unit_candidates(chunks)
            try:
                return await cls._rerank_multimodal_units(
                    runtime,
                    snapshot,
                    TextEmbeddingContent(text=query) if isinstance(query, str) else query,
                    unit_candidates,
                    top_k,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                if isinstance(query, ImageEmbeddingContent):
                    raise
                logger.warning(
                    "Rerank failed; using retrieval order provider=%s error_type=%s",
                    snapshot.provider,
                    type(exc).__name__,
                )
                fallback = cls._apply_rerank_fallback(chunks, top_k)
                return ModelRerankResult(chunks=tuple(fallback), used_fallback=True)
        documents = [
            LangChainDocument(
                page_content=chunk_retrieval_content(chunk),
                metadata={**(chunk.metadata or {}), _SOURCE_INDEX: index},
            )
            for index, chunk in enumerate(chunks)
        ]
        try:
            reranker = RedBearRerank.for_invoke_ref(
                ref_from_view(snapshot, snapshot.tenant_id),
                pool=runtime.model_runtime,
            )
            # 省略数量时部分适配器只返回默认前三条，后续过滤无法补回其余候选。
            reranked = list(await reranker.acompress_documents(documents, query, top_n=top_k))
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning(
                "Rerank failed; using retrieval order provider=%s error_type=%s",
                snapshot.provider,
                type(exc).__name__,
            )
            fallback = cls._apply_rerank_fallback(chunks, top_k)
            return ModelRerankResult(chunks=tuple(fallback), used_fallback=True)

        reranked.sort(
            key=lambda item: float(item.metadata.get("relevance_score") or 0),
            reverse=True,
        )
        result: list[DocumentChunk] = []
        for item in reranked[:top_k]:
            index = item.metadata.get(_SOURCE_INDEX)
            if (
                not isinstance(index, int)
                or isinstance(index, bool)
                or not 0 <= index < len(chunks)
            ):
                continue
            chunk = chunks[index]
            chunk.metadata["score"] = float(item.metadata.get("relevance_score") or 0)
            result.append(chunk)
        return ModelRerankResult(chunks=tuple(result), used_fallback=False)

    @staticmethod
    async def _search_units_by_text(
        embedding: Any,
        store: Any,
        text_query: str,
        options: RetrievalSearchOptions,
    ) -> list[UnitCandidate]:
        """Embed a text query and recall text units from a multimodal index."""

        query_vector = await _embed_text_query(embedding, text_query)
        return await store.search_units_by_vector(query_vector, options)

    @staticmethod
    async def _resolve_final_parent_chunks(
        store: AsyncElasticSearchRetrieval,
        candidates: Sequence[RetrievalCandidate],
        chunks: list[DocumentChunk],
        targets: Sequence[RetrievalTarget],
    ) -> list[DocumentChunk]:
        """Resolve parents only after all ranking, preserving final result order."""

        children_by_kb: dict[uuid.UUID, list[DocumentChunk]] = {}
        for candidate, chunk in zip(candidates, chunks, strict=True):
            if return_reference(chunk):
                children_by_kb.setdefault(candidate.knowledge_id, []).append(chunk)
        if not children_by_kb:
            return chunks
        indices = {target.knowledge_id: target.index_name for target in targets}
        resolved_by_id: dict[tuple[uuid.UUID, str, str], DocumentChunk] = {}
        for knowledge_id, children in children_by_kb.items():
            resolved = await store.resolve_parent_chunks(children, indices[knowledge_id])
            for chunk in resolved:
                resolved_by_id[(knowledge_id, str(chunk.metadata.get("document_id")),
                                str(chunk.metadata.get("doc_id")))] = chunk

        result: list[DocumentChunk] = []
        seen: set[tuple[uuid.UUID, str, str]] = set()
        for candidate, chunk in zip(candidates, chunks, strict=True):
            if return_reference(chunk):
                parent = resolved_by_id.get(
                    (candidate.knowledge_id, str(chunk.metadata.get("document_id")),
                     str(return_reference(chunk)))
                )
                if parent is None:
                    continue
                parent = parent.model_copy(deep=True)
                parent.metadata["score"] = chunk.metadata["score"]
                chunk = parent
            key = (candidate.knowledge_id, str(chunk.metadata.get("document_id")),
                   str(chunk.metadata.get("doc_id")))
            if key not in seen:
                seen.add(key)
                result.append(chunk)
        return result

    @staticmethod
    def _unit_to_chunk(candidate: UnitCandidate) -> DocumentChunk:
        """Materialize a unit candidate as a chunk carrying its unit identity."""

        chunk = candidate.chunk.model_copy(deep=True)
        metadata = dict(chunk.metadata or {})
        metadata.update(
            _unit_id=candidate.unit_id,
            _unit_kind=candidate.kind.value,
            _chunk_id=candidate.chunk_id,
            _return_chunk_id=candidate.return_chunk_id,
            score=candidate.score,
        )
        metadata[_UNIT_CONTENT] = candidate.content
        if candidate.asset_file_id is not None:
            metadata["_asset_file_id"] = candidate.asset_file_id
        chunk.metadata = metadata
        return chunk

    @staticmethod
    def _chunks_to_unit_candidates(
        chunks: Sequence[DocumentChunk],
    ) -> list[UnitCandidate]:
        """Rebuild unit candidates from unit-tagged chunks.

        Multimodal unit recall tags each hit's metadata with ``_unit_*`` keys;
        chunks lacking them are treated as plain text units (their content is
        the retrieval text), keeping non-unit callers working.
        """

        candidates: list[UnitCandidate] = []
        for chunk in chunks:
            metadata = chunk.metadata or {}
            score = float(metadata.get("score") or 0)
            chunk_id = str(metadata.get("_chunk_id") or metadata.get("doc_id") or "")
            kind_raw = metadata.get("_unit_kind") or RetrievalUnitKind.TEXT.value
            unit_content = metadata.get(_UNIT_CONTENT)
            candidates.append(
                UnitCandidate(
                    unit_id=str(metadata.get("_unit_id") or f"{chunk_id}:text"),
                    chunk_id=chunk_id,
                    return_chunk_id=str(
                        metadata.get("_return_chunk_id")
                        or metadata.get("parent_id")
                        or chunk_id
                    ),
                    kind=RetrievalUnitKind(kind_raw),
                    asset_file_id=metadata.get("_asset_file_id"),
                    content=(
                        unit_content
                        if isinstance(unit_content, str)
                        else chunk_retrieval_content(chunk)
                    ),
                    score=score,
                    chunk=chunk,
                )
            )
        return candidates

    @classmethod
    async def _rerank_multimodal_units(
        cls,
        runtime: ProcessRuntime,
        snapshot: ModelRuntimeSnapshot,
        query: TextEmbeddingContent | ImageEmbeddingContent,
        candidates: Sequence[UnitCandidate],
        top_k: int,
    ) -> ModelRerankResult:
        """Rerank unit candidates directly; collapse to chunks afterwards.

        Each unit is one rerank document, so candidate count == unit count ==
        top_n is fully controlled. Over-limit lists are truncated by score with
        a warning instead of failing the request.
        """

        if not is_qwen3_vl_rerank_view(snapshot):
            raise KnowledgeError.from_code(
                "KB_IMAGE_RERANK_MODEL_UNSUPPORTED",
            )

        trimmed = select_units_for_rerank(
            candidates,
            max_text=_MAX_MULTIMODAL_RERANK_TEXT_VIEWS,
            max_image=_MAX_MULTIMODAL_RERANK_IMAGE_VIEWS,
        )
        asset_ids_by_kb: dict[uuid.UUID, list[str]] = {}
        for candidate in trimmed:
            if candidate.kind is not RetrievalUnitKind.IMAGE or not candidate.asset_file_id:
                continue
            raw_kb_id = (candidate.chunk.metadata or {}).get("knowledge_id")
            try:
                knowledge_id = uuid.UUID(str(raw_kb_id))
            except (TypeError, ValueError):
                continue
            asset_ids_by_kb.setdefault(knowledge_id, []).append(candidate.asset_file_id)
        images: dict[str, ImageEmbeddingContent] = {}
        for knowledge_id, kb_asset_ids in asset_ids_by_kb.items():
            images.update(
                await resolve_storage_images_async(
                    runtime,
                    knowledge_id,
                    list(dict.fromkeys(kb_asset_ids)),
                    phase="rerank",
                )
            )

        views: list[RerankCandidateView] = []
        kept: list[UnitCandidate] = []
        for unit in trimmed:
            if unit.kind is RetrievalUnitKind.TEXT:
                text = unit.content
                if not text.strip():
                    continue
                if num_tokens_from_string(text) > 8_000:
                    logger.warning(
                        "event=kb_multimodal_rerank_unit_skipped reason=text_token_limit "
                        "unit_id=%s",
                        unit.unit_id,
                    )
                    continue
                views.append(
                    RerankCandidateView(
                        chunk_index=len(kept),
                        kind="text",
                        content=text,
                    )
                )
                kept.append(unit)
            else:
                image = images.get(unit.asset_file_id or "")
                if image is None:
                    continue
                views.append(
                    RerankCandidateView(
                        chunk_index=len(kept),
                        kind="image",
                        image_index=0,
                        content=image.data_uri,
                    )
                )
                kept.append(unit)

        if not views:
            return ModelRerankResult(chunks=(), used_fallback=False)

        try:
            reranker = RedBearRerank.for_invoke_ref(
                ref_from_view(snapshot, snapshot.tenant_id),
                pool=runtime.model_runtime,
            )
            scores = await reranker.arerank_multimodal(
                query,
                tuple(views),
                top_n=len(views),
            )
        except asyncio.CancelledError:
            raise
        except MultimodalInputLimitError as exc:
            raise map_multimodal_error(exc, operation="rerank") from exc
        except Exception as exc:
            raise map_multimodal_error(exc, operation="rerank") from exc

        scored_units: list[UnitCandidate] = []
        for score in scores:
            if score.input_index < 0 or score.input_index >= len(kept):
                raise KnowledgeError.from_code(
                    "KB_MULTIMODAL_RERANK_RESPONSE_INVALID",
                    http_status_override=500,
                )
            unit = kept[score.input_index]
            scored_units.append(
                replace(unit, score=score.relevance_score)
            )

        ranked_units = sorted(scored_units, key=lambda unit: -unit.score)
        ranked_chunks: list[DocumentChunk] = []
        for unit in ranked_units[:top_k]:
            # Preserve original identities, including legacy blocks without unit metadata.
            chunk = unit.chunk.model_copy(deep=True)
            chunk.metadata["score"] = unit.score
            ranked_chunks.append(chunk)
        return ModelRerankResult(
            chunks=tuple(ranked_chunks),
            used_fallback=False,
        )

    @staticmethod
    def _seed_model_fallback_scores(
        candidates: Sequence[RetrievalCandidate],
        plan: RerankPlan,
    ) -> list[RetrievalCandidate]:
        if plan.mode is not RerankMode.RERANKING_MODEL:
            return list(candidates)
        result = []
        for candidate in candidates:
            if candidate.final_score is not None:
                result.append(candidate)
                continue
            metadata = candidate.chunk.metadata or {}
            score = float(metadata["score"]) if metadata.get("score") is not None else 0.5
            result.append(candidate.with_final_score(score))
        return result

    @staticmethod
    def _candidate_score(candidate: RetrievalCandidate) -> float:
        if candidate.final_score is not None:
            return candidate.final_score
        return float((candidate.chunk.metadata or {}).get("score") or 0)

    @staticmethod
    async def _build_metadata_filter_groups(
        runtime: ProcessRuntime,
        request: KnowledgeRetrievalRequest,
        preparation: RetrievalPreparation,
    ) -> list[FilterGroup]:
        if request.metadata_filter_mode is MetadataFilterMode.DISABLED:
            return []
        common_fields = set(preparation.common_metadata_defs)
        groups = [
            FilterGroup(
                [
                    FilterCondition(
                        condition.field,
                        condition.operator,
                        condition.value,
                    )
                    for condition in group.conditions
                    if condition.field in common_fields
                ],
                group.logic,
            )
            for group in request.metadata_filters
            if any(condition.field in common_fields for condition in group.conditions)
        ]
        if (
            groups
            or bool(request.metadata_filters)
            or request.metadata_filter_mode is MetadataFilterMode.MANUAL
            or request.metadata_filters_resolved
        ):
            return groups
        if preparation.metadata_llm is None:
            return []
        llm = RedBearChatModel.for_invoke_ref(
            ref_from_view(
                preparation.metadata_llm,
                preparation.metadata_llm.tenant_id,
            ),
            pool=runtime.model_runtime,
        )
        return await generate_filter_groups(
            request.query_text or "",
            dict(preparation.common_metadata_defs),
            llm,
        )

    @staticmethod
    def _resolve_rerank_score_threshold(request: KnowledgeRetrievalRequest) -> float:
        if request.rerank_score_threshold is not None:
            return request.rerank_score_threshold
        if request.vector_similarity_weight is not None:
            return request.vector_similarity_weight
        return 0.1

    @staticmethod
    def _apply_rerank_fallback(
        chunks: Sequence[DocumentChunk],
        top_k: int,
    ) -> list[DocumentChunk]:
        result = list(chunks[:top_k])
        for chunk in result:
            chunk.metadata.setdefault("score", 0.5)
        return result

    @staticmethod
    def _preserves_evidence_graph_context(
        preparation: RetrievalPreparation,
    ) -> bool:
        return (
            len(preparation.targets) == 1
            and preparation.targets[0].params.retrieve_type is RetrieveType.Graph
            and preparation.graph is not None
            and preparation.graph.pipeline is GraphPipeline.EVIDENCE
        )

    @staticmethod
    def _round_robin_chunk_groups(
        groups: Sequence[Sequence[RetrievalCandidate]],
    ) -> list[RetrievalCandidate]:
        positions = [0 for _ in groups]
        result: list[RetrievalCandidate] = []
        while True:
            progressed = False
            for index, group in enumerate(groups):
                if positions[index] >= len(group):
                    continue
                result.append(group[positions[index]])
                positions[index] += 1
                progressed = True
            if not progressed:
                return result

    @staticmethod
    def _deduplicate_graph_items(
        items: Sequence[Any],
        key_field: str,
    ) -> list[Any]:
        seen: set[str] = set()
        result: list[Any] = []
        for item in items:
            key = KnowledgeRetrievalService._graph_item_key(item, key_field)
            if key and key not in seen:
                seen.add(key)
                result.append(item)
        return result

    @classmethod
    def _build_graph_context_chunks(
        cls,
        entities: Sequence[Any],
        relationships: Sequence[Any],
    ) -> list[DocumentChunk]:
        chunks: list[DocumentChunk] = []
        if entities:
            chunks.append(cls._graph_entities_to_chunk(entities))
        if relationships:
            chunks.append(cls._graph_relationships_to_chunk(relationships))
        return chunks

    @classmethod
    def _graph_entities_to_chunk(cls, entities: Sequence[Any]) -> DocumentChunk:
        return DocumentChunk(
            page_content="\n".join(
                ["Entities:"]
                + [
                    cls._format_graph_entity_line(entity, index)
                    for index, entity in enumerate(entities, start=1)
                ]
            ),
            metadata={
                "doc_id": "graph_entities",
                "chunk_type": "graph_entities",
                "retrieval_source": "graph",
                "graph_item_type": "entities",
                "score": 1,
                "graph_score": 1,
                "graph_item_count": len(entities),
                "source_chunk_ids": cls._graph_items_unique_list(
                    entities,
                    "source_chunk_ids",
                ),
            },
        )

    @classmethod
    def _graph_relationships_to_chunk(
        cls,
        relationships: Sequence[Any],
    ) -> DocumentChunk:
        return DocumentChunk(
            page_content="\n".join(
                ["Relationships:"]
                + [
                    cls._format_graph_relationship_line(relationship, index)
                    for index, relationship in enumerate(relationships, start=1)
                ]
            ),
            metadata={
                "doc_id": "graph_relationships",
                "chunk_type": "graph_relationships",
                "retrieval_source": "graph",
                "graph_item_type": "relationships",
                "score": 1,
                "graph_score": 1,
                "graph_item_count": len(relationships),
                "source_chunk_ids": cls._graph_items_unique_list(
                    relationships,
                    "source_chunk_ids",
                ),
            },
        )

    @classmethod
    def _format_graph_entity_line(cls, entity: Any, index: int) -> str:
        entity_key = cls._graph_item_text(entity, "entity_key")
        entity_name = cls._graph_item_text(entity, "entity_name") or entity_key
        description = cls._graph_item_text(entity, "description")
        parts = [entity_name or "unknown"]
        if description:
            parts.append(description)
        return f"{index}. " + " - ".join(parts)

    @classmethod
    def _format_graph_relationship_line(cls, relationship: Any, index: int) -> str:
        relation_key = cls._graph_item_text(relationship, "relation_key")
        from_name = (
            cls._graph_item_text(relationship, "from_entity_name")
            or cls._graph_item_text(relationship, "from_entity_key")
            or cls._graph_item_text(relationship, "src_id")
        )
        to_name = (
            cls._graph_item_text(relationship, "to_entity_name")
            or cls._graph_item_text(relationship, "to_entity_key")
            or cls._graph_item_text(relationship, "tgt_id")
        )
        connector = "->" if cls._graph_item_value(relationship, "directed") is not False else "--"
        endpoints = (
            f"{from_name} {connector} {to_name}"
            if from_name and to_name
            else from_name or to_name
        )
        parts = [endpoints or relation_key or "unknown"]
        label = (
            cls._graph_item_text(relationship, "predicate")
            or cls._graph_item_text(relationship, "label")
        )
        description = cls._graph_item_text(relationship, "description")
        if label:
            parts.append(label)
        if description:
            parts.append(description)
        return f"{index}. " + " - ".join(parts)

    @classmethod
    def _graph_items_unique_list(cls, items: Sequence[Any], key: str) -> list[str]:
        seen: set[str] = set()
        result: list[str] = []
        for item in items:
            for value in cls._graph_item_list(item, key):
                if value not in seen:
                    seen.add(value)
                    result.append(value)
        return result

    @staticmethod
    def _graph_item_value(item: Any, key: str) -> Any:
        return item.get(key) if isinstance(item, dict) else getattr(item, key, None)

    @classmethod
    def _graph_item_text(cls, item: Any, key: str) -> str:
        value = cls._graph_item_value(item, key)
        return str(value).strip() if value is not None else ""

    @classmethod
    def _graph_item_list(cls, item: Any, key: str) -> list[str]:
        value = cls._graph_item_value(item, key)
        if value is None:
            return []
        if isinstance(value, (list, tuple, set)):
            return [str(nested).strip() for nested in value if str(nested).strip()]
        text = str(value).strip()
        return [text] if text else []

    @classmethod
    def _filter_graph_items_by_chunk_paths(
        cls,
        items: Sequence[Any],
        chunks: Sequence[DocumentChunk],
        key_field: str,
        projection_type: str,
    ) -> list[Any]:
        keys = cls._graph_projection_keys_from_chunks(chunks, projection_type)
        if not keys:
            return []
        return [
            item
            for item in items
            if cls._graph_item_key(item, key_field) in keys
        ]

    @staticmethod
    def _graph_projection_keys_from_chunks(
        chunks: Sequence[DocumentChunk],
        projection_type: str,
    ) -> set[str]:
        keys: set[str] = set()
        for chunk in chunks:
            paths = (chunk.metadata or {}).get("match_paths") or []
            if not isinstance(paths, list):
                continue
            for path in paths:
                if not isinstance(path, dict) or path.get("evidence_type") != projection_type:
                    continue
                key = str(path.get("evidence_key") or "")
                if key:
                    keys.add(key)
        return keys

    @staticmethod
    def _graph_item_key(item: Any, key_field: str) -> str:
        value = item.get(key_field) if isinstance(item, dict) else getattr(item, key_field, "")
        return str(value or "")

    @staticmethod
    def _include_document_ids(
        chunks: Sequence[DocumentChunk],
        document_ids: list[str] | None,
    ) -> list[DocumentChunk]:
        if document_ids is None:
            return list(chunks)
        include = set(document_ids)
        return [
            chunk
            for chunk in chunks
            if (chunk.metadata or {}).get("document_id") in include
        ]

    @staticmethod
    def _new_retrieval_log_id() -> str:
        return uuid.uuid4().hex[:8]

    @classmethod
    def _build_retrieval_start_log_fields(
        cls,
        log_id: str,
        request: KnowledgeRetrievalRequest,
        principal: Principal,
        timings: RetrievalTimings,
    ) -> dict[str, Any]:
        normalized_query = request.normalized_query
        return {
            "id": log_id,
            "actor": cls._compact_id(principal.actor_id),
            "kb_count": len(request.kb_ids),
            "ex_id_count": len(request.ex_ids),
            "knowledge_base_count": len(request.knowledge_bases),
            "query_len": len(request.query_text or ""),
            "query_modality": normalized_query.modality,
            "type": request.retrieve_type,
            "top_k": request.top_k,
            "top_n": request.top_n,
            "enable_graph_retrieval": request.enable_graph_retrieval,
            "metadata_mode": request.metadata_filter_mode,
            "async_mode": "native",
        } | timings.as_log_fields()

    @staticmethod
    def _validated_image_query(
        request: KnowledgeRetrievalRequest,
    ) -> ImageEmbeddingContent | None:
        normalized = request.normalized_query
        if not isinstance(normalized, ImageRetrievalQuery):
            return None
        if request.metadata_filter_mode is MetadataFilterMode.AUTO:
            raise KnowledgeError.from_code(
                "KB_IMAGE_AUTO_METADATA_UNSUPPORTED",
            )
        validated = validate_image_data_uri(normalized.content)
        return ImageEmbeddingContent(
            media_type=validated.media_type,
            data_uri=validated.data_uri,
            decoded_bytes=validated.decoded_bytes,
        )

    @staticmethod
    def _validate_image_targets(
        preparation: RetrievalPreparation,
        image_query: ImageEmbeddingContent | None,
    ) -> None:
        if image_query is None:
            return
        for target in preparation.targets:
            if target.params.retrieve_type not in {
                RetrieveType.SEMANTIC,
                RetrieveType.HYBRID,
            } or target.params.enable_graph_retrieval:
                raise KnowledgeError.from_code(
                    "KB_IMAGE_TARGET_CONFIG_UNSUPPORTED",
                )
            if not is_qwen3_vl_embedding_view(target.embedding):
                raise KnowledgeError.from_code(
                    "KB_IMAGE_EMBEDDING_MODEL_UNSUPPORTED",
                )
            if target.params.retrieve_type is RetrieveType.HYBRID:
                local_plan = target.params.local_rerank
                if local_plan is None or local_plan.mode is RerankMode.WEIGHTED_SCORE:
                    raise KnowledgeError.from_code(
                        "KB_IMAGE_HYBRID_RERANK_REQUIRED",
                    )
                if local_plan.model is None or not is_qwen3_vl_rerank_view(
                    local_plan.model
                ):
                    request_error_code = getattr(
                        preparation,
                        "request_reranker_error_code",
                        None,
                    )
                    if request_error_code is not None:
                        raise KnowledgeError.from_code(request_error_code)
                    raise KnowledgeError.from_code(
                        "KB_IMAGE_RERANK_MODEL_UNSUPPORTED",
                    )
        global_plan = preparation.global_rerank
        if global_plan is None:
            return
        if global_plan.mode is RerankMode.WEIGHTED_SCORE:
            raise KnowledgeError.from_code(
                "KB_IMAGE_WEIGHTED_GLOBAL_RERANK_UNSUPPORTED",
            )
        if global_plan.model is None or not is_qwen3_vl_rerank_view(
            global_plan.model
        ):
            request_error_code = getattr(
                preparation,
                "request_reranker_error_code",
                None,
            )
            if request_error_code is not None:
                raise KnowledgeError.from_code(request_error_code)
            raise KnowledgeError.from_code(
                "KB_IMAGE_GLOBAL_RERANK_MODEL_UNSUPPORTED",
            )

    @classmethod
    def _finish_empty(
        cls,
        log_id: str,
        started_at: float,
        reason: str,
        timings: RetrievalTimings,
    ) -> KnowledgeRetrievalResult:
        logger.info(
            "[Retrieval] finish %s",
            cls._format_log_fields(
                {
                    "id": log_id,
                    "reason": reason,
                    "target_count": 0,
                    "final_count": 0,
                    "elapsed_ms": cls._elapsed_ms(started_at),
                    "async_mode": "native",
                }
                | timings.as_log_fields()
            ),
        )
        return KnowledgeRetrievalResult()

    @classmethod
    def _log_target_done(
        cls,
        target: RetrievalTarget,
        vector_count: int,
        full_text_count: int,
        merged_count: int,
        result_count: int,
        started_at: float,
        *,
        local_rerank: bool = False,
        timings: RetrievalTimings | None = None,
    ) -> None:
        logger.info(
            "[Retrieval] target_done %s",
            cls._format_log_fields(
                {
                    "kb_id": cls._compact_id(target.knowledge_id),
                    "index": target.index_name,
                    "type": target.params.retrieve_type,
                    "vector_kept": vector_count,
                    "fulltext_kept": full_text_count,
                    "merged": merged_count,
                    "local_rerank": local_rerank,
                    "result_count": result_count,
                    "elapsed_ms": cls._elapsed_ms(started_at),
                    "async_mode": "native",
                }
                | cls._timing_log_fields(timings)
            ),
        )

    @classmethod
    def _log_finalize(
        cls,
        log_id: str | None,
        candidates_count: int,
        unique_count: int,
        global_rerank: bool,
        threshold: float | None,
        result_count: int,
        timings: RetrievalTimings | None,
    ) -> None:
        logger.info(
            "[Retrieval] finalize %s",
            cls._format_log_fields(
                {
                    "id": log_id or "unknown",
                    "candidates": candidates_count,
                    "deduped": unique_count,
                    "global_rerank": global_rerank,
                    "threshold": threshold if threshold is not None else "none",
                    "result_count": result_count,
                    "async_mode": "native",
                }
                | cls._timing_log_fields(timings)
            ),
        )

    @classmethod
    def _log_metadata_filter(
        cls,
        log_id: str,
        request: KnowledgeRetrievalRequest,
        preparation: RetrievalPreparation,
        filter_groups: list[FilterGroup],
        document_ids: list[str] | None,
    ) -> None:
        logger.info(
            "[Retrieval] metadata_filter %s",
            cls._format_log_fields(
                {
                    "id": log_id,
                    "mode": request.metadata_filter_mode,
                    "effective": bool(filter_groups),
                    "common_fields": len(preparation.common_metadata_defs),
                    "effective_groups": len(filter_groups),
                    "matched_documents": (
                        len(document_ids) if document_ids is not None else "none"
                    ),
                    "async_mode": "native",
                }
            ),
        )

    @staticmethod
    def _timing_log_fields(timings: RetrievalTimings | None) -> dict[str, int]:
        return (
            timings.as_log_fields()
            if timings is not None
            else RetrievalTimings().as_log_fields()
        )

    @classmethod
    def _format_log_fields(cls, fields: dict[str, Any]) -> str:
        return " ".join(
            f"{key}={cls._format_log_value(value)}" for key, value in fields.items()
        )

    @classmethod
    def _format_log_value(cls, value: Any) -> str:
        if value is None:
            return "none"
        if isinstance(value, bool):
            return str(value).lower()
        if isinstance(value, Enum):
            return str(value.value)
        if isinstance(value, (list, tuple, set)):
            return "[" + ",".join(cls._format_log_value(item) for item in value) + "]"
        return str(value)

    @classmethod
    def _compact_ids(cls, values: Sequence[Any], limit: int = 10) -> list[str]:
        compacted = [cls._compact_id(value) for value in values[:limit]]
        if len(values) > limit:
            compacted.append(f"+{len(values) - limit}")
        return compacted

    @staticmethod
    def _compact_id(value: Any) -> str:
        text = str(value)
        return text[:8] if len(text) > 8 else text

    @staticmethod
    def _elapsed_ms(started_at: float) -> int:
        return max(0, int((time.perf_counter() - started_at) * 1000))

    @classmethod
    def _record_timing(
        cls,
        timings: RetrievalTimings | None,
        field: str,
        started_at: float,
    ) -> None:
        del cls
        _record_elapsed(timings, field, started_at)


__all__ = ["KnowledgeRetrievalService"]
