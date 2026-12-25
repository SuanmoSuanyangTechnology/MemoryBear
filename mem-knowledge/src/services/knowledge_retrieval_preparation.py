"""Resolve retrieval targets into request-local scalar snapshots."""

from __future__ import annotations

import hashlib
import json
import logging
import uuid
from dataclasses import dataclass, replace
from typing import Any, cast

from redbear_model import (
    ModelConfigDeprecatedError,
    ModelConfigInactiveError,
    ModelConfigNotFoundError,
)
from redbear_model.bindings import client as model_bindings
from redbear_model.contracts import requires_bound_routing
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..api.dependencies import Principal
from ..api.schemas.chunk import (
    IMAGE_QUERY_TOP_N,
    ImageRetrievalQuery,
    KnowledgeBaseConfig,
    KnowledgeRetrievalSource,
    RetrievalPolicy,
    RetrievalPolicyRequest,
    RetrieveType,
)
from ..api.schemas.knowledge_metadata import MetadataFilterMode
from ..api.schemas.knowledge_retrieval import KnowledgeRetrievalRequest
from ..api.schemas.rerank import RerankMode, RerankWeights
from ..errors import KnowledgeError
from ..errors.mapping import map_model_error
from ..errors.model_errors import ModelRole
from ..integrations.model.views import (
    is_qwen3_vl_embedding_view,
    is_qwen3_vl_rerank_view,
)
from ..models.owned import ChunkIndexBuild, Chunk, Document, Knowledge, KnowledgeShare, PermissionType
from ..models.owned.chunk_jobs import KnnStage
from ..parser_configuration import to_runtime
from ..rag.knowledge_graph.config import (
    GraphPipeline,
    GraphPipelineConfigError,
    is_graph_enabled,
    resolve_graph_pipeline,
)
from ..rag.retrieval.async_elasticsearch import collection_name_for_knowledge
from ..rag.retrieval.models import (
    GraphRetrievalSnapshot,
    GraphTargetSnapshot,
    ModelRuntimeSnapshot,
    RerankPlan,
    RerankWeightsSnapshot,
    RetrievalParams,
    RetrievalPreparation,
    RetrievalTarget,
)
from ..repositories import qa
from ..repositories.model_registry import AsyncSQLModelRegistry
from ..repositories.parser_configuration import knowledge_configuration
from .knowledge_metadata import KnowledgeMetadataService

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class _KnowledgeRef:
    knowledge: Knowledge
    config: KnowledgeBaseConfig | None
    faq_scope: dict[str, Any] | None = None
    qa: qa.Library | None = None


@dataclass(frozen=True)
class RetrievalPolicyModelTarget:
    embedding: ModelRuntimeSnapshot
    reranker: ModelRuntimeSnapshot | None


@dataclass(frozen=True)
class _RetrievalPreparationWithModelError(RetrievalPreparation):
    request_reranker_error_code: str | None = None


def _supports_qwen3_vl_embedding(snapshot: ModelRuntimeSnapshot) -> bool:
    return is_qwen3_vl_embedding_view(snapshot)


def _supports_qwen3_vl_rerank(snapshot: ModelRuntimeSnapshot | None) -> bool:
    return snapshot is not None and is_qwen3_vl_rerank_view(snapshot)


def select_effective_reranker(
    *,
    request_has_rerank_id: bool,
    request_reranker: ModelRuntimeSnapshot | None,
    fallback_reranker: ModelRuntimeSnapshot | None,
) -> ModelRuntimeSnapshot | None:
    return request_reranker if request_has_rerank_id else fallback_reranker


def build_retrieval_policy(
    *,
    targets: tuple[RetrievalPolicyModelTarget, ...],
    request_reranker: ModelRuntimeSnapshot | None,
    request_has_rerank_id: bool,
) -> RetrievalPolicy:
    if not targets:
        raise ValueError("retrieval policy requires at least one target")
    embeddings_support_image = all(
        _supports_qwen3_vl_embedding(target.embedding) for target in targets
    )
    global_reranker = select_effective_reranker(
        request_has_rerank_id=request_has_rerank_id,
        request_reranker=request_reranker,
        fallback_reranker=targets[0].reranker,
    )
    semantic_requires_reranker = len(targets) > 1
    semantic_supports_image = embeddings_support_image and (
        not semantic_requires_reranker or _supports_qwen3_vl_rerank(global_reranker)
    )
    if len(targets) == 1:
        local_reranker = select_effective_reranker(
            request_has_rerank_id=request_has_rerank_id,
            request_reranker=request_reranker,
            fallback_reranker=targets[0].reranker,
        )
        hybrid_supports_image = embeddings_support_image and _supports_qwen3_vl_rerank(
            local_reranker
        )
    else:
        hybrid_supports_image = (
            embeddings_support_image
            and all(_supports_qwen3_vl_rerank(target.reranker) for target in targets)
            and _supports_qwen3_vl_rerank(global_reranker)
        )
    return RetrievalPolicy(
        semantic=("text", "image") if semantic_supports_image else ("text",),
        hybrid=("text", "image") if hybrid_supports_image else ("text",),
    )


class KnowledgeRetrievalPreparation:
    @classmethod
    async def prepare_faq_with_db(cls, db, request, principal):
        from ..rag.faq.index import FAQTarget
        from ..repositories.wiki_faq.retrieval import has_eligible, scope_for_target

        refs = await cls._resolve_retrievable_refs(db, request, principal, require_chunks=False)
        refs = cls._filter_rag_capable_refs(request, refs)
        targets = []
        for ref in refs:
            if cls._resolve_retrieve_type(request, ref.config) is not RetrieveType.WIKI_FAQ:
                continue
            scope = await scope_for_target(db, ref.knowledge)
            if not await has_eligible(db, scope):
                continue
            if ref.knowledge.embedding_id is None:
                raise KnowledgeError.from_code("KB_RETRIEVAL_EMBEDDING_MODEL_NOT_CONFIGURED")
            embedding = await cls._snapshot_model(
                db, ref.knowledge.embedding_id, principal.tenant_id, model_role=ModelRole.EMBEDDING
            )
            params = cls._build_retrieval_params(request, ref.config)
            targets.append(
                FAQTarget(
                    scope=scope,
                    embedding=embedding,
                    top_k=params.top_k,
                    score_threshold=params.vector_similarity_weight,
                )
            )
        return tuple(targets)

    @classmethod
    async def _resolve_policy_refs(
        cls,
        db: AsyncSession,
        request: RetrievalPolicyRequest,
        principal: Principal,
    ) -> list[_KnowledgeRef]:
        refs: list[_KnowledgeRef] = []
        seen: set[uuid.UUID] = set()
        for knowledge_id in request.kb_ids:
            single_request = request.model_copy(update={"kb_ids": [knowledge_id]})
            resolved = await cls._resolve_retrievable_refs(
                db,
                single_request,
                principal,
                require_chunks=False,
                require_active=False,
            )
            if not resolved:
                raise KnowledgeError.from_code(
                    "KB_RETRIEVAL_KNOWLEDGE_NOT_FOUND",
                )
            for ref in resolved:
                if ref.knowledge.id in seen:
                    continue
                seen.add(ref.knowledge.id)
                refs.append(ref)
        return refs

    @classmethod
    async def prepare_policy_with_db(
        cls,
        db: AsyncSession,
        request: RetrievalPolicyRequest,
        principal: Principal,
        *,
        allow_qa: bool = True,
    ) -> RetrievalPolicy:
        refs = await cls._resolve_policy_refs(db, request, principal)
        refs = cls._filter_rag_capable_refs(request, refs)
        if not refs:
            raise KnowledgeError.from_code(
                "KB_RETRIEVAL_KNOWLEDGE_NOT_FOUND",
            )
        if any(ref.knowledge.is_qa for ref in refs):
            if not allow_qa:
                raise KnowledgeError.from_code("KB_RETRIEVAL_KNOWLEDGE_NOT_FOUND")
            return RetrievalPolicy()
        targets: list[RetrievalPolicyModelTarget] = []
        for ref in refs:
            knowledge = ref.knowledge
            if knowledge.embedding_id is None:
                raise KnowledgeError.from_code("KB_RETRIEVAL_EMBEDDING_MODEL_NOT_CONFIGURED")
            embedding = await cls._snapshot_model(
                db, knowledge.embedding_id, principal.tenant_id, model_role=ModelRole.EMBEDDING
            )
            if embedding is None:
                raise KnowledgeError.from_code("KB_EMBEDDING_MODEL_CONFIG_INVALID")
            try:
                reranker = await cls._snapshot_model(
                    db, knowledge.reranker_id, principal.tenant_id, model_role=ModelRole.RERANK
                )
            except KnowledgeError:
                reranker = None
            targets.append(
                RetrievalPolicyModelTarget(
                    embedding=embedding,
                    reranker=reranker,
                )
            )
        request_reranker = await cls._snapshot_model(
            db, request.rerank_id, principal.tenant_id, model_role=ModelRole.RERANK
        )
        if request.rerank_id is not None and request_reranker is None:
            raise KnowledgeError.from_code("KB_RERANK_MODEL_CONFIG_INVALID")
        return build_retrieval_policy(
            targets=tuple(targets),
            request_reranker=request_reranker,
            request_has_rerank_id=request.rerank_id is not None,
        )

    @classmethod
    async def prepare_with_db(
        cls,
        db: AsyncSession,
        request: KnowledgeRetrievalRequest,
        principal: Principal,
    ) -> RetrievalPreparation:
        refs = await cls._resolve_prepared_refs(db, request, principal)
        target_count = len(refs)
        local_selections = [
            cls._resolve_local_selection(request, ref.config, target_count) for ref in refs
        ]
        # 兼容早期未绑定重排模型的存量问答库。
        for i, ref in enumerate(refs):
            if (
                ref.qa
                and not ref.knowledge.reranker_id
                and not request.rerank_id
                and not local_selections[i][2]
                and cls._resolve_retrieve_type(request, ref.config) is RetrieveType.HYBRID
            ):
                local_selections[i] = (RerankMode.WEIGHTED_SCORE, cls._resolve_weights(None), False)
        single_retrieve_type = (
            cls._resolve_retrieve_type(request, refs[0].config) if target_count == 1 else None
        )
        global_selection = cls._resolve_global_selection(
            request,
            target_count,
            single_retrieve_type,
        )
        if (
            refs
            and global_selection
            and refs[0].qa
            and not refs[0].knowledge.reranker_id
            and not request.rerank_id
            and not global_selection[2]
        ):
            global_selection = RerankMode.WEIGHTED_SCORE, cls._resolve_weights(None), False
        global_mode = global_selection[0] if global_selection is not None else None
        cls._validate_weighted_selections(
            request,
            refs,
            local_selections,
            global_mode,
        )
        targets = [
            await cls._build_target(
                db,
                request,
                principal,
                ref,
                local_selection=local_selections[index],
                global_mode=global_mode,
                target_index=index,
                target_count=target_count,
            )
            for index, ref in enumerate(refs)
        ]
        cls._validate_weighted_targets(targets, global_mode)
        metadata_defs_by_kb = {
            target.knowledge_id: (
                await KnowledgeMetadataService.get_metadata_defs_for_filtering_async(
                    db,
                    target.knowledge_id,
                )
            )
            for target in targets
            if target.faq is None and target.qa is None
        }
        common_metadata_defs = cls._get_common_metadata_defs(metadata_defs_by_kb)
        metadata_llm = None
        if (
            refs
            and request.metadata_filter_mode is MetadataFilterMode.AUTO
            and not request.metadata_filters
            and not request.metadata_filters_resolved
            and common_metadata_defs
        ):
            try:
                metadata_llm = await cls._snapshot_model(
                    db, refs[0].knowledge.llm_id, principal.tenant_id, model_role=ModelRole.LLM
                )
            except KnowledgeError:
                metadata_llm = None
        graph = await cls._build_graph_snapshot(db, request, principal, refs, targets)
        single_evidence_graph_target = (
            graph is not None
            and graph.pipeline is GraphPipeline.EVIDENCE
            and len(targets) == 1
            and targets[0].params.retrieve_type is RetrieveType.Graph
        )
        request_reranker = None
        request_reranker_error_code = None
        single_hybrid_uses_request_model = (
            request.rerank_id is not None
            and target_count == 1
            and targets[0].params.retrieve_type is RetrieveType.HYBRID
            and targets[0].params.local_rerank is not None
            and targets[0].params.local_rerank.mode is RerankMode.RERANKING_MODEL
        )
        request_model_required = (
            request.rerank_id is not None
            and not single_evidence_graph_target
            and (single_hybrid_uses_request_model or global_mode is RerankMode.RERANKING_MODEL)
        )
        if request_model_required:
            try:
                request_reranker = await cls._snapshot_model(
                    db, request.rerank_id, principal.tenant_id, model_role=ModelRole.RERANK
                )
            except KnowledgeError as exc:
                request_reranker_error_code = exc.code
                logger.warning(
                    "Request rerank model resolution failed code=%s error_type=%s",
                    exc.code,
                    type(exc.__cause__ or exc).__name__,
                )
        if single_hybrid_uses_request_model:
            local_plan = targets[0].params.local_rerank
            if local_plan is not None:
                targets[0] = replace(
                    targets[0],
                    params=replace(
                        targets[0].params,
                        local_rerank=replace(local_plan, model=request_reranker),
                    ),
                )
        global_rerank = None
        if global_selection is not None and not single_evidence_graph_target:
            mode, weights, _ = global_selection
            global_rerank = RerankPlan(
                mode=mode,
                weights=weights,
                model=select_effective_reranker(
                    request_has_rerank_id=request.rerank_id is not None,
                    request_reranker=request_reranker,
                    fallback_reranker=targets[0].reranker if targets else None,
                )
                if mode is RerankMode.RERANKING_MODEL
                else None,
                compatibility_fallback=mode is RerankMode.RERANKING_MODEL,
                recompute_keywords=(target_count > 1 and mode is RerankMode.WEIGHTED_SCORE),
            )
        return _RetrievalPreparationWithModelError(
            targets=tuple(targets),
            tenant_id=principal.tenant_id,
            metadata_defs_by_kb=metadata_defs_by_kb,
            common_metadata_defs=common_metadata_defs,
            metadata_llm=metadata_llm,
            graph=graph,
            request_reranker=request_reranker,
            global_rerank=global_rerank,
            request_reranker_error_code=request_reranker_error_code,
        )

    @classmethod
    def _filter_rag_capable_refs(
        cls,
        request: KnowledgeRetrievalRequest | RetrievalPolicyRequest,
        refs: list[_KnowledgeRef],
    ) -> list[_KnowledgeRef]:
        allowed = []
        for ref in refs:
            if ref.knowledge.is_qa:
                allowed.append(ref)
                continue
            # Policy describes original-text modes and has no per-target retrieve_type.
            retrieve_type = (
                RetrieveType.HYBRID if isinstance(request, RetrievalPolicyRequest)
                else cls._resolve_retrieve_type(request, ref.config)
            )
            if retrieve_type in {
                RetrieveType.PARTICIPLE, RetrieveType.SEMANTIC, RetrieveType.HYBRID,
            } and ref.knowledge.index_strategy not in {"rag", "rag_wiki"}:
                logger.info(
                    "[Retrieval] skip knowledge_id=%s reason=rag_not_enabled",
                    ref.knowledge.id,
                )
                continue
            allowed.append(ref)
        if refs and not allowed:
            raise KnowledgeError.from_code("KB_RETRIEVAL_RAG_NOT_ENABLED")
        return allowed

    @classmethod
    async def _resolve_prepared_refs(
        cls,
        db: AsyncSession,
        request: KnowledgeRetrievalRequest,
        principal: Principal,
    ) -> list[_KnowledgeRef]:
        from ..repositories.wiki_faq.retrieval import has_eligible, scope_for_target

        refs = await cls._resolve_retrievable_refs(db, request, principal, require_chunks=False)
        refs = cls._filter_rag_capable_refs(request, refs)
        # V1 混查时，图片、文件名等文档专属条件只作用于支持的库。
        # 若筛选后只剩问答库，仍返回具体校验错误，避免把不支持的查询当作零命中。
        allow_skipping_qa = request.source is KnowledgeRetrievalSource.EXTERNAL_API and any(
            not ref.knowledge.is_qa for ref in refs
        )
        # 首批索引可能先于知识库汇总计数可用。只复核计数为零的普通检索目标。
        uncounted = [
            ref.knowledge.id
            for ref in refs
            if not ref.knowledge.is_qa
            and not ref.knowledge.chunk_num
            and cls._resolve_retrieve_type(request, ref.config)
            in {
                RetrieveType.PARTICIPLE,
                RetrieveType.SEMANTIC,
                RetrieveType.HYBRID,
            }
        ]
        indexed = set()
        if uncounted:
            indexed = set(await db.scalars(
                select(Document.kb_id).distinct().where(
                    Document.kb_id.in_(uncounted),
                    Document.status == 1,
                    Document.chunks_delete_requested_at.is_(None),
                    select(Chunk.chunk_id).where(
                        Chunk.document_id == Document.id,
                        Chunk.knowledge_id == Document.kb_id,
                        Chunk.deleted.is_(False),
                        Chunk.status == 1,
                        Chunk.is_enabled.is_(True),
                        Chunk.index_status == "done",
                        Chunk.indexed_revision == Chunk.revision,
                    ).exists(),
                )
            ))
        prepared = []
        for ref in refs:
            if ref.knowledge.is_qa:
                from .qa.retrieval import query_error

                error = query_error(request, cls._resolve_retrieve_type(request, ref.config))
                if error is not None:
                    if allow_skipping_qa:
                        logger.info(
                            "V1 混合检索跳过不支持当前查询的问答库 knowledge_id=%s reason=%s",
                            ref.knowledge.id,
                            error.code,
                        )
                        continue
                    raise error
                lib = await qa.load_library(db, ref.knowledge.id, active_only=True)
                if lib is not None and lib.tenant_id == principal.tenant_id:
                    prepared.append(replace(ref, qa=lib))
                continue
            if cls._resolve_retrieve_type(request, ref.config) is RetrieveType.WIKI_FAQ:
                scope = await scope_for_target(db, ref.knowledge)
                if await has_eligible(db, scope):
                    prepared.append(replace(ref, faq_scope=scope))
            elif ref.knowledge.is_retrievable_leaf or ref.knowledge.id in indexed:
                prepared.append(ref)
        return prepared

    @classmethod
    async def resolve_metadata_document_ids(
        cls,
        db: AsyncSession,
        preparation: RetrievalPreparation,
        filter_groups: list[Any],
    ) -> list[str] | None:
        if not filter_groups:
            return None
        from ..rag.metadata.filter_engine import MetadataFilterEngine

        document_ids: set[uuid.UUID] = set()
        engine = MetadataFilterEngine(db)
        for target in preparation.targets:
            metadata_defs = preparation.metadata_defs_by_kb.get(target.knowledge_id)
            if metadata_defs is None:
                continue
            matched = await engine.execute_async(
                target.knowledge_id,
                filter_groups,
                metadata_defs,
            )
            document_ids.update(matched)
        return [str(document_id) for document_id in document_ids]

    @classmethod
    async def _resolve_retrievable_refs(
        cls,
        db: AsyncSession,
        request: KnowledgeRetrievalRequest | RetrievalPolicyRequest,
        principal: Principal,
        *,
        require_chunks: bool = True,
        require_active: bool = True,
    ) -> list[_KnowledgeRef]:
        allowed_statuses = (1,) if require_active else (0, 1)
        requested = list(request.kb_ids)
        ex_ids = getattr(request, "ex_ids", None)
        if ex_ids:
            result = await db.execute(
                select(Knowledge.id).where(
                    Knowledge.external_id.in_(ex_ids),
                    Knowledge.workspace_id == principal.workspace_id,
                    Knowledge.status.in_(allowed_statuses),
                )
            )
            requested.extend(result.scalars().all())
        knowledge_bases = getattr(request, "knowledge_bases", ())
        explicit = {config.kb_id: config for config in knowledge_bases}
        requested.extend(explicit)
        refs: list[_KnowledgeRef] = []
        positions: dict[uuid.UUID, int] = {}

        def append(items: list[_KnowledgeRef]) -> None:
            for item in items:
                position = positions.get(item.knowledge.id)
                if position is None:
                    positions[item.knowledge.id] = len(refs)
                    refs.append(item)
                elif item.config is not None:
                    refs[position] = item

        for knowledge_id in cls._unique_ids(requested):
            result = await db.execute(
                select(Knowledge).where(
                    Knowledge.id == knowledge_id,
                    Knowledge.workspace_id == principal.workspace_id,
                    Knowledge.status.in_(allowed_statuses),
                )
            )
            knowledge = result.scalars().first()
            if knowledge is None or knowledge.permission_id not in {
                PermissionType.Private, PermissionType.Share,
            }:
                continue
            append(
                await cls._expand_folder(
                    db,
                    knowledge,
                    explicit.get(knowledge_id),
                    explicit,
                    set(),
                    require_chunks=require_chunks,
                    require_active=require_active,
                )
            )
        return refs

    @classmethod
    async def _expand_folder(
        cls,
        db: AsyncSession,
        knowledge: Knowledge,
        inherited_config: KnowledgeBaseConfig | None,
        explicit: dict[uuid.UUID, KnowledgeBaseConfig],
        visited: set[uuid.UUID],
        *,
        require_chunks: bool = True,
        require_active: bool = True,
    ) -> list[_KnowledgeRef]:
        allowed_statuses = (1,) if require_active else (0, 1)
        if knowledge.status not in allowed_statuses or knowledge.id in visited:
            return []
        config = explicit.get(knowledge.id) or inherited_config
        if knowledge.permission_id == PermissionType.Share:
            share_result = await db.execute(
                select(KnowledgeShare.source_kb_id).where(
                    KnowledgeShare.target_kb_id == knowledge.id,
                    KnowledgeShare.target_workspace_id == knowledge.workspace_id,
                )
            )
            refs = []
            for source_id in share_result.scalars().all():
                source_result = await db.execute(
                    select(Knowledge).where(
                        Knowledge.id == source_id, Knowledge.status.in_(allowed_statuses)
                    )
                )
                source = source_result.scalars().first()
                if source is not None:
                    refs.extend(
                        await cls._expand_folder(
                            db,
                            source,
                            config,
                            explicit,
                            visited | {cast(uuid.UUID, knowledge.id)},
                            require_chunks=require_chunks,
                            require_active=require_active,
                        )
                    )
            return refs
        # Model capabilities are independent of whether documents have produced chunks.
        if not knowledge.is_folder and (not require_chunks or knowledge.is_retrievable_leaf):
            return [_KnowledgeRef(knowledge, config)]
        if not knowledge.is_folder:
            return []
        visited = {*visited, knowledge.id}
        result = await db.execute(
            select(Knowledge).where(
                Knowledge.parent_id == knowledge.id,
                Knowledge.workspace_id == knowledge.workspace_id,
                Knowledge.status.in_(allowed_statuses),
            )
        )
        refs = []
        for child in result.scalars().all():
            refs.extend(
                await cls._expand_folder(
                    db,
                    child,
                    config,
                    explicit,
                    visited,
                    require_chunks=require_chunks,
                    require_active=require_active,
                )
            )
        return refs

    @classmethod
    async def _build_target(
        cls,
        db: AsyncSession,
        request: KnowledgeRetrievalRequest,
        principal: Principal,
        ref: _KnowledgeRef,
        *,
        local_selection: tuple[RerankMode, RerankWeightsSnapshot, bool] | None = None,
        global_mode: RerankMode | None = None,
        target_index: int = 0,
        target_count: int = 1,
    ) -> RetrievalTarget:
        knowledge = ref.knowledge
        selection = local_selection or cls._resolve_local_selection(
            request,
            ref.config,
            target_count,
        )
        local_mode, local_weights, _ = selection
        retrieve_type = cls._resolve_retrieve_type(request, ref.config)
        if knowledge.embedding_id is None:
            raise KnowledgeError.from_code("KB_RETRIEVAL_EMBEDDING_MODEL_NOT_CONFIGURED")
        embedding = await cls._snapshot_model(
            db, knowledge.embedding_id, principal.tenant_id, model_role=ModelRole.EMBEDDING
        )
        if embedding is None:
            raise KnowledgeError.from_code("KB_EMBEDDING_MODEL_CONFIG_INVALID")
        reranker = None
        if cls._target_reranker_required(
            retrieve_type=retrieve_type,
            local_mode=local_mode,
            global_mode=global_mode,
            target_index=target_index,
            target_count=target_count,
            request_has_rerank_id=request.rerank_id is not None,
        ):
            if knowledge.reranker_id is None:
                raise KnowledgeError.from_code("KB_RETRIEVAL_RERANK_MODEL_NOT_CONFIGURED")
            reranker = await cls._snapshot_model(
                db, knowledge.reranker_id, principal.tenant_id, model_role=ModelRole.RERANK
            )
            if reranker is None:
                raise KnowledgeError.from_code("KB_RERANK_MODEL_CONFIG_INVALID")
        local_plan = RerankPlan(
            mode=local_mode,
            weights=local_weights,
            model=reranker if local_mode is RerankMode.RERANKING_MODEL else None,
            compatibility_fallback=local_mode is RerankMode.RERANKING_MODEL,
        )
        params = cls._build_retrieval_params(request, ref.config, local_rerank=local_plan)
        faq = None
        if retrieve_type is RetrieveType.WIKI_FAQ:
            from ..rag.faq.index import FAQTarget

            faq = FAQTarget(
                scope=ref.faq_scope,
                embedding=embedding,
                top_k=params.top_k,
                score_threshold=params.vector_similarity_weight,
            )
        return RetrievalTarget(
            knowledge_id=knowledge.id,
            workspace_id=knowledge.workspace_id,
            index_name=(
                ref.qa.index_name
                if ref.qa is not None
                else faq.index_name
                if faq is not None
                else knowledge.chunk_index_name or collection_name_for_knowledge(knowledge.id)
            ),
            params=params,
            embedding=embedding,
            reranker=reranker,
            faq=faq,
            qa=ref.qa,
        )

    @classmethod
    async def _build_graph_snapshot(
        cls,
        db: AsyncSession,
        request: KnowledgeRetrievalRequest,
        principal: Principal,
        refs: list[_KnowledgeRef],
        targets: list[RetrievalTarget],
    ) -> GraphRetrievalSnapshot | None:
        query_text = request.query_text
        if query_text is None:
            return None
        knowledge_by_id = {ref.knowledge.id: ref.knowledge for ref in refs}
        snapshots = []
        pipelines: set[GraphPipeline] = set()
        for target in targets:
            if not (
                target.params.retrieve_type is RetrieveType.Graph
                or (
                    target.params.retrieve_type is RetrieveType.HYBRID
                    and target.params.enable_graph_retrieval
                )
            ):
                continue
            knowledge = knowledge_by_id[target.knowledge_id]
            parser_config = to_runtime(knowledge_configuration(knowledge))
            if not is_graph_enabled(parser_config):
                if target.params.retrieve_type is RetrieveType.Graph:
                    raise KnowledgeError.from_code(
                        "KB_GRAPH_DISABLED",
                    )
                continue
            try:
                pipeline = resolve_graph_pipeline(parser_config)
            except GraphPipelineConfigError as exc:
                raise KnowledgeError.from_code(
                    "KB_GRAPH_CONFIG_INVALID",
                ) from exc
            if (
                target.params.retrieve_type is RetrieveType.HYBRID
                and pipeline is not GraphPipeline.EVIDENCE
            ):
                continue
            llm = await cls._snapshot_model(
                db, knowledge.llm_id, principal.tenant_id, model_role=ModelRole.LLM
            )
            if llm is None:
                raise KnowledgeError.from_code("KB_RETRIEVAL_GRAPH_LLM_NOT_CONFIGURED")
            pipelines.add(pipeline)
            snapshots.append(
                GraphTargetSnapshot(
                    knowledge_id=knowledge.id,
                    workspace_id=knowledge.workspace_id,
                    chunk_index_name=target.index_name,
                    graph_index_name=f"graphrag_{knowledge.workspace_id}",
                    pipeline=pipeline,
                    llm=llm,
                    embedding=target.embedding,
                )
            )
        if not snapshots:
            return None
        if len(pipelines) != 1:
            raise KnowledgeError.from_code(
                "KB_GRAPH_PIPELINE_MISMATCH",
            )
        # 同模型 KNN 迁移与换模型重建共用索引命名，按所属知识库和活动代次核对。
        original_indexes = {s.knowledge_id: collection_name_for_knowledge(s.knowledge_id) for s in snapshots}
        builds = {s.knowledge_id for s in snapshots if s.chunk_index_name != original_indexes[s.knowledge_id]}
        by_target = {}
        if builds:
            rows = await db.execute(
                select(
                    ChunkIndexBuild.knowledge_id, ChunkIndexBuild.target_index, ChunkIndexBuild.status,
                    ChunkIndexBuild.source_index, ChunkIndexBuild.source_embedding_id, ChunkIndexBuild.target_embedding_id,
                ).where(ChunkIndexBuild.knowledge_id.in_(builds))
            )
            by_target = {(r.knowledge_id, r.target_index): r for r in rows}

        eligible = set()
        candidates = set()
        for s in snapshots:
            if not s.embedding.require_projection_id or s.embedding.provider == "composite":
                continue
            mid = s.embedding.model_config_id
            job = by_target.get((s.knowledge_id, s.chunk_index_name))
            original = original_indexes[s.knowledge_id]
            if s.chunk_index_name != original and not (
                job is not None
                and job.status in (KnnStage.WATCHING, KnnStage.FINISHED, KnnStage.WATCH_FAILED, KnnStage.REVERTING)
                and job.source_embedding_id == job.target_embedding_id == mid
                and job.source_index == original
            ):
                continue
            eligible.add((s.knowledge_id, s.chunk_index_name))
            candidates.add(mid)
        compatible = set()
        if candidates:
            try:
                compatible = await model_bindings.legacy_projections(principal.tenant_id, sorted(candidates))
            except (model_bindings.Unavailable, model_bindings.Rejected):
                logger.warning("无法核实旧图谱投影归属，仅检索与当前模型匹配的投影")
        for i, s in enumerate(snapshots):
            job = by_target.get((s.knowledge_id, s.chunk_index_name))
            if (s.knowledge_id, s.chunk_index_name) in eligible and s.embedding.model_config_id in compatible:
                snapshots[i] = replace(s, embedding=replace(s.embedding, require_projection_id=False))
            elif job is not None and job.status in ("done", "graph_pending"):
                # 从受保护组切回普通配置，也不得命中切换前的无标记向量。
                snapshots[i] = replace(s, embedding=replace(s.embedding, require_projection_id=True))
        return GraphRetrievalSnapshot(query_text, snapshots[0].pipeline, tuple(snapshots))

    @staticmethod
    async def _snapshot_model(
        db: AsyncSession,
        model_id: uuid.UUID | None,
        tenant_id: uuid.UUID,
        *,
        model_role: ModelRole,
    ) -> ModelRuntimeSnapshot | None:
        if model_id is None:
            return None
        registry = AsyncSQLModelRegistry(db)
        try:
            config = await registry.get_model_config(model_id, tenant_id)
        except Exception as exc:
            raise map_model_error(exc, model_role=model_role) from exc
        # 可见性已在 registry 本地过滤（None = 不存在或跨租户不可见，统一按 NotFound 出码）
        if config is None:
            exc = ModelConfigNotFoundError(model_id)
            raise map_model_error(exc, model_role=model_role) from exc
        if config.is_deprecated:
            exc = ModelConfigDeprecatedError(model_id)
            raise map_model_error(exc, model_role=model_role, visibility_proven=True) from exc
        if not config.is_active:
            exc = ModelConfigInactiveError(model_id)
            raise map_model_error(exc, model_role=model_role, visibility_proven=True) from exc
        # Invocation tenant (caller), not the config owner: public models are owned by
        # the system tenant while platform channels resolve under the caller's tenant.
        return ModelRuntimeSnapshot(
            model_config_id=config.model_config_id,
            tenant_id=tenant_id,
            model_name=config.name,
            provider=config.provider.value,
            profile=config.profile,
            require_projection_id=requires_bound_routing(
                config.provider, config.custom_channel_id, config.config
            ),
            config_fingerprint=hashlib.sha256(
                json.dumps(config.config, sort_keys=True, default=str).encode()
            ).hexdigest(),
        )

    @staticmethod
    def _build_retrieval_params(
        request: KnowledgeRetrievalRequest,
        config: KnowledgeBaseConfig | None,
        *,
        local_rerank: RerankPlan | None = None,
    ) -> RetrievalParams:
        fields = config.model_fields_set if config else set()

        def value(name: str, fallback: Any) -> Any:
            if config is not None and name in fields and getattr(config, name) is not None:
                return getattr(config, name)
            return fallback

        vector_weight = value("vector_similarity_weight", request.vector_similarity_weight)
        rerank_threshold = value("rerank_score_threshold", request.rerank_score_threshold)
        if rerank_threshold is None:
            rerank_threshold = vector_weight if vector_weight is not None else 0.1
        top_k = int(value("top_k", request.top_k))
        top_n = (
            IMAGE_QUERY_TOP_N
            if isinstance(request.normalized_query, ImageRetrievalQuery)
            else max(top_k, int(request.top_n or 20))
        )
        return RetrievalParams(
            similarity_threshold=float(value("similarity_threshold", request.similarity_threshold)),
            vector_similarity_weight=vector_weight,
            top_k=top_k,
            top_n=top_n,
            retrieve_type=value("retrieve_type", request.retrieve_type),
            rerank_score_threshold=float(rerank_threshold),
            enable_graph_retrieval=(
                request.graph_retrieval_mix_enabled_for(config)
                if value("retrieve_type", request.retrieve_type) is RetrieveType.HYBRID
                else False
            ),
            local_rerank=local_rerank,
        )

    @staticmethod
    def _resolve_weights(weights: RerankWeights | None) -> RerankWeightsSnapshot:
        effective = weights or RerankWeights()
        return RerankWeightsSnapshot(
            semantic_weight=effective.semantic_weight,
            participle_weight=effective.participle_weight,
        )

    @classmethod
    def _resolve_local_selection(
        cls,
        request: KnowledgeRetrievalRequest,
        config: KnowledgeBaseConfig | None,
        target_count: int,
    ) -> tuple[RerankMode, RerankWeightsSnapshot, bool]:
        if cls._resolve_retrieve_type(request, config) is RetrieveType.WIKI_FAQ:
            # FAQ 本地仍是纯向量召回；请求级重排配置仅作用于跨库汇总。
            return RerankMode.RERANKING_MODEL, cls._resolve_weights(None), False
        if config is not None and config.rerank_mode is not None:
            return config.rerank_mode, cls._resolve_weights(config.rerank_weights), True
        if (
            target_count == 1
            and cls._resolve_retrieve_type(request, config) is RetrieveType.HYBRID
            and request.rerank_mode is not None
        ):
            return request.rerank_mode, cls._resolve_weights(request.rerank_weights), True
        return RerankMode.RERANKING_MODEL, cls._resolve_weights(None), False

    @classmethod
    def _resolve_global_selection(
        cls,
        request: KnowledgeRetrievalRequest,
        target_count: int,
        single_retrieve_type: RetrieveType | None,
    ) -> tuple[RerankMode, RerankWeightsSnapshot, bool] | None:
        if target_count == 1:
            return None
        mode = request.rerank_mode or RerankMode.RERANKING_MODEL
        return mode, cls._resolve_weights(request.rerank_weights), request.rerank_mode is not None

    @staticmethod
    def _target_reranker_required(
        *,
        retrieve_type: RetrieveType,
        local_mode: RerankMode,
        global_mode: RerankMode | None,
        target_index: int,
        target_count: int,
        request_has_rerank_id: bool,
    ) -> bool:
        if retrieve_type is RetrieveType.HYBRID and local_mode is RerankMode.RERANKING_MODEL:
            return not (target_count == 1 and request_has_rerank_id)
        return (
            global_mode is RerankMode.RERANKING_MODEL
            and target_index == 0
            and not request_has_rerank_id
        )

    @staticmethod
    def _resolve_retrieve_type(
        request: KnowledgeRetrievalRequest,
        config: KnowledgeBaseConfig | None,
    ) -> RetrieveType:
        if (
            config is not None
            and "retrieve_type" in config.model_fields_set
            and config.retrieve_type is not None
        ):
            return config.retrieve_type
        return request.retrieve_type

    @staticmethod
    def _embedding_space_key(
        snapshot: ModelRuntimeSnapshot,
    ) -> tuple[str, str]:
        return (
            snapshot.provider.strip().lower(),
            snapshot.model_name.strip(),
        )

    @classmethod
    def _validate_weighted_targets(
        cls,
        targets: list[RetrievalTarget],
        global_mode: RerankMode | None,
    ) -> None:
        for target in targets:
            local_plan = target.params.local_rerank
            if local_plan is None or local_plan.mode is not RerankMode.WEIGHTED_SCORE:
                continue
            cls._validate_weighted_target(target)
        if global_mode is not RerankMode.WEIGHTED_SCORE:
            return
        embedding_spaces = {cls._embedding_space_key(target.embedding) for target in targets}
        if len(embedding_spaces) > 1:
            raise KnowledgeError.from_code(
                "KB_WEIGHTED_RERANK_EMBEDDING_MISMATCH",
            )

    @classmethod
    def _validate_weighted_selections(
        cls,
        request: KnowledgeRetrievalRequest,
        refs: list[_KnowledgeRef],
        local_selections: list[tuple[RerankMode, RerankWeightsSnapshot, bool]],
        global_mode: RerankMode | None,
    ) -> None:
        for ref, selection in zip(refs, local_selections, strict=True):
            # Only local weighted fusion requires hybrid recall. Global fusion
            # scores candidates from any supported local text retrieval mode.
            if selection[0] is not RerankMode.WEIGHTED_SCORE:
                continue
            params = cls._build_retrieval_params(request, ref.config)
            cls._validate_weighted_params(params)

    @staticmethod
    def _validate_weighted_target(target: RetrievalTarget) -> None:
        KnowledgeRetrievalPreparation._validate_weighted_params(target.params)

    @staticmethod
    def _validate_weighted_params(params: RetrievalParams) -> None:
        if params.retrieve_type is not RetrieveType.HYBRID:
            raise KnowledgeError.from_code(
                "KB_WEIGHTED_RERANK_REQUIRES_HYBRID",
            )
        if params.enable_graph_retrieval:
            raise KnowledgeError.from_code(
                "KB_WEIGHTED_RERANK_GRAPH_UNSUPPORTED",
            )

    @staticmethod
    def _get_common_metadata_defs(
        definitions: dict[uuid.UUID, dict[str, dict[str, Any]]],
    ) -> dict[str, dict[str, Any]]:
        if not definitions:
            return {}
        values = list(definitions.values())
        common = {}
        for name, definition in values[0].items():
            if all(
                name in item and item[name].get("type") == definition.get("type")
                for item in values[1:]
            ):
                common[name] = dict(definition)
        return common

    @staticmethod
    def _unique_ids(values: list[uuid.UUID]) -> list[uuid.UUID]:
        return list(dict.fromkeys(values))


__all__ = [
    "KnowledgeRetrievalPreparation",
    "RetrievalPolicyModelTarget",
    "build_retrieval_policy",
    "select_effective_reranker",
]
