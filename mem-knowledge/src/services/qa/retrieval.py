"""按问法召回，按条目排序。ES 不负责决定可见性或返回最终答案。"""

from dataclasses import replace
from uuid import UUID

from elasticsearch import NotFoundError
from sqlalchemy import select

from ...api.schemas.chunk import ImageRetrievalQuery, RetrieveType
from ...api.schemas.knowledge_metadata import MetadataFilterMode
from ...api.schemas.qa_entries import normalized
from ...errors import KnowledgeError
from ...errors.mapping import map_text_embedding_error
from ...models.owned import QAEntry
from ...rag.models.chunk import DocumentChunk
from ...rag.qa.index import embed_query, exact_key, projection_text
from ...rag.retrieval.elasticsearch_queries import (
    build_vector_script_query,
    full_text_hits_to_chunks,
    vector_hits_to_chunks,
)
from ...rag.retrieval.models import RetrievalCandidate, TargetRetrievalResult
from ...rag.retrieval.rerank import RerankEngine
from ...repositories import qa

MAX_DEPTH = 500
MAX_ROUNDS = 5


def validate(request, kind, config):
    if isinstance(request.normalized_query, ImageRetrievalQuery):
        raise KnowledgeError.from_code("KB_FAQ_IMAGE_QUERY_UNSUPPORTED")
    if request.file_names_filter:
        raise KnowledgeError.from_code("KB_FAQ_FILE_FILTER_UNSUPPORTED")
    if request.metadata_filter_mode is not MetadataFilterMode.DISABLED:
        if any(g.conditions for g in request.metadata_filters):
            raise KnowledgeError.from_code("KB_FAQ_METADATA_FILTER_UNSUPPORTED")
        if (
            request.metadata_filter_mode is MetadataFilterMode.AUTO
            and not request.metadata_filters_resolved
        ):
            raise KnowledgeError.from_code("KB_FAQ_AUTO_METADATA_UNSUPPORTED")
    if kind not in {RetrieveType.HYBRID, RetrieveType.SEMANTIC, RetrieveType.PARTICIPLE} or (
        kind is RetrieveType.HYBRID and request.graph_retrieval_mix_enabled_for(config)
    ):
        raise KnowledgeError.from_code("KB_VALIDATION_ERROR", diagnostic="问答库仅支持文本检索")


async def _eligible(db, lib, ids, text):
    if not ids:
        return {}
    rows = await db.scalars(
        select(QAEntry).where(
            lib.active,
            QAEntry.id.in_(ids),
            QAEntry.is_enabled,
            QAEntry.index_status == "ready",
        )
    )
    key = normalized(text)
    return {
        str(row.id): row
        for row in rows
        if all(normalized(q) != key for q in row.negative_questions)
    }


def _candidates(lib, rows, channels, text):
    # 每条取各通道最佳分，不因重复命中积累额外权重。
    by_id = {}
    for channel, hits in channels:
        for hit in hits:
            meta = hit.metadata
            identity = meta["doc_id"]
            row = rows.get(identity)
            if not row or row.row_version != meta["row_version"]:
                continue
            questions = [row.standard_question, *row.similar_questions]
            position = meta["position"]
            # 两个编辑可同时准备下一版本。只接受 PG 胜出内容对应的索引文本。
            if not 0 <= position < len(questions) or hit.page_content != projection_text(
                lib, questions, row.standard_answer, position
            ):
                continue
            if channel == "exact":
                position = next(
                    (n for n, q in enumerate(questions) if normalized(q) == normalized(text)), None
                )
                if position is None:
                    continue
            elif lib.question_index_mode == "combined":
                position = None
            score = 1.0 if channel == "exact" else min(1.0, meta["score"])
            old = by_id.get(identity)
            semantic = old.semantic_score if old else None
            keyword = old.participle_score if old else None
            if channel in ("semantic", "exact"):
                semantic = max(score, semantic or 0)
            if channel in ("keyword", "exact"):
                keyword = max(score, keyword or 0)
            chunk = old.chunk if old else None
            if chunk is None or chunk.metadata["score"] < score:
                chunk = DocumentChunk(
                    page_content=hit.page_content,
                    metadata={
                        "chunk_type": "qa_entry",
                        "doc_id": identity,
                        "qa_id": identity,
                        "knowledge_id": str(lib.kb_id),
                        "row_version": row.row_version,
                        "match_type": "combined"
                        if position is None
                        else "similar"
                        if position
                        else "standard",
                        "matched_question": questions[position] if position is not None else None,
                        "score": score,
                    },
                )
            by_id[identity] = RetrievalCandidate(
                chunk, lib.kb_id, semantic, keyword, None, chunk.metadata["score"], len(by_id)
            )
    return sorted(by_id.values(), key=lambda c: -c.final_score)


async def search(runtime, client, target, request, ranker):
    lib = target.qa
    params = target.params
    text = request.query_text
    if not await client.indices.exists(index=lib.index_name):
        return TargetRetrievalResult(candidates=())
    vector = None
    if params.retrieve_type != RetrieveType.PARTICIPLE:
        try:
            vector = await embed_query(runtime, lib, target.embedding, text)
        except Exception as exc:
            mapped = map_text_embedding_error(exc)
            if mapped is not None:
                raise mapped from exc
            raise
    depth = min(MAX_DEPTH, max(2 * params.top_k, params.top_n))
    candidates = []
    for _ in range(MAX_ROUNDS):

        async def query(condition, size=depth):
            return await client.search(
                index=lib.index_name, query=condition, size=size, source_excludes=["vector"]
            )

        try:
            exact = await query({"term": {"exact": exact_key(text)}})
            channels = [("exact", full_text_hits_to_chunks(exact, None))]
            if params.retrieve_type != RetrieveType.SEMANTIC:
                keyword = await query({"match": {"page_content": text}})
                channels.append(
                    (
                        "keyword",
                        full_text_hits_to_chunks(
                            keyword,
                            params.similarity_threshold
                            if params.retrieve_type == RetrieveType.HYBRID
                            else None,
                        ),
                    )
                )
            if vector:
                semantic = await query(build_vector_script_query(vector, []))
                channels.append(
                    ("semantic", vector_hits_to_chunks(semantic, params.vector_similarity_weight))
                )
        except NotFoundError:
            return TargetRetrievalResult(candidates=())
        ids = {UUID(hit.metadata["doc_id"]) for _, hits in channels for hit in hits}
        async with runtime.database.async_session() as db:
            rows = await _eligible(db, lib, ids, text)
            candidates = _candidates(lib, rows, channels, text)
        if (
            len(candidates) >= params.top_k
            or depth >= MAX_DEPTH
            or all(len(hits) < depth for _, hits in channels)
        ):
            break
        depth = min(MAX_DEPTH, 2 * depth)
    if params.retrieve_type == RetrieveType.HYBRID and candidates:
        exact = [
            c
            for c in candidates
            if normalized(c.chunk.metadata["matched_question"] or "") == normalized(text)
        ]
        exact_ids = {c.chunk.metadata["qa_id"] for c in exact}
        others = [c for c in candidates if c.chunk.metadata["qa_id"] not in exact_ids]
        slots = params.top_k - len(exact)
        ranked = []
        if slots > 0 and others:
            ranked = await RerankEngine(model_ranker=ranker).rank(
                query=text,
                candidates=others,
                plan=params.local_rerank,
                top_k=slots,
                score_threshold=params.rerank_score_threshold,
            )
        candidates = exact + ranked
    return TargetRetrievalResult(
        candidates=tuple(candidates[: params.top_k]), query_vector=tuple(vector) if vector else None
    )


async def hydrate(runtime, request, principal, targets, chunks):
    """重排也可能耗时。只对最终命中重新确认共享、库启停、数据集、修订和反例。"""
    from ..knowledge_retrieval_preparation import KnowledgeRetrievalPreparation

    libs = {str(t.knowledge_id): t.qa for t in targets if t.qa is not None}
    if not libs:
        return chunks
    ids = {}
    for chunk in chunks:
        meta = chunk.metadata
        if meta.get("chunk_type") == "qa_entry":
            ids.setdefault(meta["knowledge_id"], set()).add(UUID(meta["qa_id"]))
    if not ids:
        return chunks
    async with runtime.database.async_session() as db:
        refs = await KnowledgeRetrievalPreparation._resolve_retrievable_refs(
            db, request, principal, require_chunks=False
        )
        allowed = {str(ref.knowledge.id) for ref in refs if ref.knowledge.is_qa}
        current = {}
        for key, keys in ids.items():
            if key not in allowed or key not in libs:
                continue
            original = libs[key]
            fresh = await qa.load_library(db, original.kb_id, active_only=True)
            if fresh is None or replace(fresh, version=original.version) != original:
                continue
            current[key] = await _eligible(db, fresh, keys, request.query_text)
        result = []
        for chunk in chunks:
            meta = chunk.metadata
            if meta.get("chunk_type") == "qa_entry":
                row = current.get(meta["knowledge_id"], {}).get(meta["qa_id"])
                if not row or row.row_version != meta["row_version"]:
                    continue
                meta.pop("row_version")
                meta.update(
                    content_revision=row.content_revision,
                    question=row.standard_question,
                    answer=row.standard_answer,
                    source=row.source,
                )
                chunk.page_content = f"问题：{row.standard_question}\n答案：{row.standard_answer}"
            result.append(chunk)
        return result
