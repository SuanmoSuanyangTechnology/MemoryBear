"""分块管理、PG 提交与旧接口的索引等待。"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, replace

from elasticsearch import ApiError, TransportError
from sqlalchemy import func, select

from ..api.schemas.chunk import ChunkCreate, ChunkType, ChunkUpdate
from ..application.runtime import ProcessRuntime
from ..errors import KnowledgeError
from ..models.owned import Chunk, Document
from ..rag.models.chunk import DocumentChunk
from ..rag.retrieval.async_elasticsearch import AsyncChunkStore
from ..rag.retrieval.elasticsearch_queries import build_chunk_record_filter
from ..repositories.chunks import (
    CHUNK_ORDER,
    PG_ONLY,
    ChunkData,
    InvalidChunk,
    allocate_sort_ids,
    change_chunk,
    check_relations,
    chunk_rows,
    document_for_update,
    ensure_writable,
    insert_chunk,
    public_documents,
    retire,
    settle_count,
)
from . import chunk as legacy

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Mutation:
    chunk_id: str
    revision: int
    index_status: str
    chunk: dict


def chunk_view(row: Chunk, document: Document, *, versioned: bool, qa_list: bool = False) -> dict:
    data = ChunkData.from_row(row)
    result = data.as_document_chunk(document, qa_list=qa_list).model_dump(mode="json")
    if versioned:
        result.update(
            chunk_id=row.chunk_id,
            document_id=str(row.document_id),
            knowledge_id=str(row.knowledge_id),
            content=row.content,
            sort_id=row.sort_id,
            chunk_type=row.chunk_type,
            block_type=row.block_type,
            status=row.status,
            is_enabled=row.is_enabled,
            parent_id=row.parent_id,
            source_chunk_id=row.source_chunk_id,
            question=row.question,
            answer=row.answer,
            asset_file_ids=list(row.asset_file_ids),
            vision_text=row.vision_text,
            heading=row.heading,
            index_status=row.index_status,
        )
    return result


def _invalid(field: str) -> KnowledgeError:
    return KnowledgeError.from_code("KB_CHUNK_FIELD_INVALID", params={"field_name": field})


async def _mutate(
    runtime: ProcessRuntime,
    snapshot: legacy.ChunkDocumentSnapshot,
    *,
    versioned: bool,
    items: list[ChunkCreate] | None,
    chunk_id: str | None,
    payload: ChunkUpdate | None,
    batch: bool,
) -> list[Mutation]:
    if items is not None:
        if any(item.chunk_type == ChunkType.PARENT for item in items):
            raise _invalid("chunk_type")
        if len(items) > runtime.settings.max_chunk_batch_size:
            raise KnowledgeError.from_code(
                "KB_CHUNK_BATCH_LIMIT", params={"max_count": runtime.settings.max_chunk_batch_size}
            )
        if versioned:
            await asyncio.to_thread(
                legacy.validate_new_chunks, snapshot.configuration, items, batch=batch
            )

    async with runtime.database.async_session() as db, db.begin():
        document = ensure_writable(
            await db.run_sync(document_for_update, snapshot.document_id, snapshot.knowledge_id)
        )
        try:
            if items is not None:
                sort_id = await db.run_sync(allocate_sort_ids, document)
                data = [
                    replace(ChunkData.from_document_chunk(chunk), status=int(document.status == 1))
                    for chunk in legacy.build_new_chunks(snapshot, items, current_sort_id=sort_id)
                ]
                for value in data:
                    await db.run_sync(check_relations, document, value)
                rows = [await db.run_sync(insert_chunk, document, value) for value in data]
            else:
                row = await db.get(Chunk, (snapshot.document_id, chunk_id))
                if row is None or row.deleted or row.knowledge_id != snapshot.knowledge_id:
                    raise KnowledgeError.from_code("KB_CHUNK_NOT_FOUND")
                if payload is None:
                    retire(row)
                else:
                    current = ChunkData.from_row(row).as_document_chunk(document)
                    metadata = {**current.metadata, **payload.qa_metadata}
                    if versioned:
                        await asyncio.to_thread(
                            legacy.validate_chunk_length,
                            snapshot.configuration,
                            payload.chunk_content,
                            metadata,
                            current=current,
                        )
                    value = ChunkData.from_document_chunk(
                        DocumentChunk(page_content=payload.chunk_content, metadata=metadata)
                    )
                    await db.run_sync(check_relations, document, value)
                    change_chunk(row, value)
                rows = [row]
            for row in rows:
                if row.index_status == "not_required":
                    settle_count(document, row)
            document.chunks_initialized = True
            return [
                Mutation(
                    row.chunk_id,
                    row.revision,
                    row.index_status,
                    chunk_view(row, document, versioned=versioned),
                )
                for row in rows
            ]
        except InvalidChunk as exc:
            raise _invalid(exc.field) from exc


async def wait_indexed(
    runtime: ProcessRuntime, document_id: uuid.UUID, mutations: list[Mutation]
) -> None:
    waiting = {
        item.chunk_id: item.revision
        for item in mutations
        if item.index_status not in {"not_required", "done"}
    }
    deadline = asyncio.get_running_loop().time() + runtime.settings.kb_chunk_legacy_wait_seconds
    while waiting:
        async with runtime.database.async_session() as db:
            rows = (
                await db.execute(
                    select(
                        Chunk.chunk_id,
                        Chunk.revision,
                        Chunk.indexed_revision,
                        Chunk.index_status,
                        Chunk.index_error,
                    ).where(Chunk.document_id == document_id, Chunk.chunk_id.in_(waiting))
                )
            ).all()
        if len(rows) != len(waiting):
            raise KnowledgeError.from_code("KB_CONFLICT")
        for key, current, indexed, status, error in rows:
            revision = waiting[key]
            if indexed == revision or current == revision and status == "not_required":
                waiting.pop(key)
            elif current != revision:
                raise KnowledgeError.from_code("KB_CONFLICT")
            elif status == "failed":
                if error and error.startswith("{"):
                    cause = json.loads(error)
                    if cause.get("code") == "KB_CHUNK_MODEL_INPUT_RANGE":
                        raise KnowledgeError.from_code(cause["code"], params=cause["params"])
                raise KnowledgeError.from_code("KB_SEARCH_UNAVAILABLE")
        if waiting:
            if asyncio.get_running_loop().time() >= deadline:
                raise KnowledgeError.from_code("KB_SEARCH_UNAVAILABLE", http_status_override=503)
            await asyncio.sleep(0.1)


async def mutate_chunks(
    runtime: ProcessRuntime,
    snapshot: legacy.ChunkDocumentSnapshot,
    *,
    versioned: bool,
    items: list[ChunkCreate] | None = None,
    chunk_id: str | None = None,
    payload: ChunkUpdate | None = None,
    batch: bool = False,
) -> list[Mutation]:
    result = await _mutate(
        runtime,
        snapshot,
        versioned=versioned,
        items=items,
        chunk_id=chunk_id,
        payload=payload,
        batch=batch,
    )
    if any(item.index_status == "not_required" for item in result):
        await legacy.dispatch_graph_best_effort(snapshot)
    if not versioned:
        await wait_indexed(runtime, snapshot.document_id, result)
    return result


async def _ready_document(db, snapshot: legacy.ChunkDocumentSnapshot) -> Document | None:
    return await db.scalar(
        select(Document).where(
            Document.id == snapshot.document_id,
            Document.kb_id == snapshot.knowledge_id,
            *public_documents(),
        )
    )


def _body_query(snapshot: legacy.ChunkDocumentSnapshot, key: str) -> dict:
    return {
        "bool": {
            "filter": [
                {"term": {"metadata.document_id": str(snapshot.document_id)}},
                {"term": {"metadata.knowledge_id": str(snapshot.knowledge_id)}},
                build_chunk_record_filter(),
                {
                    "bool": {
                        "should": [{"term": {"metadata.doc_id": key}}, {"term": {"chunk_id": key}}],
                        "minimum_should_match": 1,
                    }
                },
            ],
            "must_not": [{"term": {"projection_deleted": True}}],
        }
    }


def _hit_id(source: dict) -> str:
    return source.get("chunk_id") or (source.get("metadata") or {}).get("doc_id") or ""


async def _es_document(runtime: ProcessRuntime, snapshot: legacy.ChunkDocumentSnapshot, key: str):
    client = await runtime.elasticsearch.client()
    index = AsyncChunkStore(client, snapshot.knowledge_id).index
    if not await client.indices.exists(index=index):
        return None
    response = await client.search(
        index=index, query=_body_query(snapshot, key), size=10, allow_partial_search_results=False
    )
    return max(
        response["hits"]["hits"],
        key=lambda h: h["_source"].get("content_revision", -1),
        default=None,
    )


async def get_chunk(
    runtime: ProcessRuntime, snapshot: legacy.ChunkDocumentSnapshot, key: str, *, versioned: bool
) -> dict:
    async with runtime.database.async_session() as db:
        document = await _ready_document(db, snapshot)
        row = await db.get(Chunk, (snapshot.document_id, key)) if document is not None else None
        if row is None or row.deleted or row.knowledge_id != snapshot.knowledge_id:
            raise KnowledgeError.from_code("KB_CHUNK_NOT_FOUND")
        view = chunk_view(row, document, versioned=versioned)
        pg_only = row.chunk_type in PG_ONLY
    from_es = runtime.settings.kb_chunk_read_from_es
    if not versioned:
        view["metadata"]["score"] = None
    if not pg_only and (not versioned or from_es):
        try:
            hit = await _es_document(runtime, snapshot, key)
        except (ApiError, TransportError) as exc:
            logger.warning(
                "查询分块兼容投影失败 document_id=%s chunk_id=%s type=%s",
                snapshot.document_id,
                key,
                type(exc).__name__,
            )
            if from_es:
                raise KnowledgeError.from_code("KB_SEARCH_UNAVAILABLE") from exc
            hit = None
        if hit is not None:
            view["vector"] = hit["_source"].get("vector")
            view["metadata"]["score"] = hit.get("_score")
            if from_es:
                view["page_content"] = hit["_source"]["page_content"]
                if versioned:
                    view["content"] = view["page_content"]
    return view


async def _analyze(client, index: str | None, text: str) -> set[str]:
    analysis = await client.indices.analyze(index=index, analyzer="ik_max_word", text=text)
    return {token["token"] for token in analysis["tokens"]}


async def _search_document(
    runtime: ProcessRuntime,
    snapshot: legacy.ChunkDocumentSnapshot,
    keywords: str | None,
    supplemental: dict[str, str],
) -> dict[str, dict]:
    client = await runtime.elasticsearch.client()
    store = AsyncChunkStore(client, snapshot.knowledge_id)
    hits = {}
    async for hit in store.iter_by_segment(
        document_id=str(snapshot.document_id),
        query=keywords,
        source_includes=["page_content", "metadata", "chunk_id", "unit_kind", "content_revision"],
    ):
        src = hit["_source"]
        if src.get("unit_kind") not in {None, "chunk_record"}:
            continue
        key = _hit_id(src)
        if key and (
            key not in hits
            or src.get("content_revision", -1) > hits[key]["_source"].get("content_revision", -1)
        ):
            hits[key] = hit
    if keywords and supplemental:
        index = store.index if await client.indices.exists(index=store.index) else None
        tokens = await _analyze(client, index, keywords)
        if tokens:
            for key, content in supplemental.items():
                if key not in hits and tokens & await _analyze(client, index, content):
                    hits[key] = {"_source": {}, "_score": None}
    return hits


def _page(items: list, page: int, pagesize: int, total: int) -> dict:
    return {
        "items": items,
        "page": {
            "page": page,
            "pagesize": pagesize,
            "total": total,
            "has_next": page * pagesize < total,
        },
    }


def _listed(row: Chunk, document: Document, *, versioned: bool, hit: dict | None) -> dict:
    view = chunk_view(row, document, versioned=versioned, qa_list=True)
    if hit and hit["_source"].get("page_content") is not None and row.chunk_type != "qa":
        view["page_content"] = hit["_source"]["page_content"]
        if versioned:
            view["content"] = view["page_content"]
    if not versioned:
        view["metadata"]["score"] = None
    return view


async def list_chunks(
    runtime: ProcessRuntime,
    snapshot: legacy.ChunkDocumentSnapshot,
    *,
    page: int,
    pagesize: int,
    keywords: str | None,
    versioned: bool,
) -> dict:
    offset = (page - 1) * pagesize
    from_es = runtime.settings.kb_chunk_read_from_es
    hits = {}
    async with runtime.database.async_session() as db:
        document = await _ready_document(db, snapshot)
        if document is None:
            return _page([], page, pagesize, 0)
        stmt = chunk_rows(document.id).where(
            Chunk.knowledge_id == snapshot.knowledge_id,
            Chunk.deleted.is_(False),
        )
        has_parent = stmt.where(Chunk.chunk_type == "parent").exists()
        parents = snapshot.parent_child_mode and bool(await db.scalar(select(has_parent)))
        outer = stmt.where(Chunk.chunk_type == "parent") if parents else stmt
        if not keywords and not from_es:
            total = await db.scalar(select(func.count()).select_from(outer.subquery()))
            rows = list(
                await db.scalars(outer.order_by(*CHUNK_ORDER).offset(offset).limit(pagesize))
            )
        else:
            rows = list(await db.scalars(stmt.order_by(*CHUNK_ORDER)))
            total = 0
        db.expunge_all()
    if keywords or from_es:
        supplemental = {row.chunk_id: row.content for row in rows if row.chunk_type in PG_ONLY}
        hits = await _search_document(runtime, snapshot, keywords, supplemental)
        scores = {}
        for row in rows:
            if row.chunk_id in hits:
                group = row.parent_id if parents and row.chunk_type == "child" else row.chunk_id
                score = hits[row.chunk_id].get("_score")
                score = score if score is not None else float("-inf")
                scores[group] = max(score, scores.get(group, float("-inf")))
        rows = [
            row
            for row in rows
            if (not parents or row.chunk_type == "parent")
            and (not keywords or row.chunk_id in scores)
        ]
        if keywords:
            rows.sort(key=lambda row: (-scores[row.chunk_id], row.sort_id, row.chunk_id))
        total = len(rows)
        rows = rows[offset : offset + pagesize]
    items = [
        _listed(
            row,
            document,
            versioned=versioned,
            hit=hits.get(row.chunk_id) if from_es and row.chunk_type not in PG_ONLY else None,
        )
        for row in rows
    ]
    if parents and rows:
        by_parent = {row.chunk_id: view for row, view in zip(rows, items, strict=True)}
        for view in items:
            view["children"] = []
        async with runtime.database.async_session() as db:
            children = list(
                await db.scalars(
                    stmt.where(
                        Chunk.chunk_type == "child", Chunk.parent_id.in_(by_parent)
                    ).order_by(*CHUNK_ORDER)
                )
            )
            db.expunge_all()
        for child in children:
            by_parent[child.parent_id]["children"].append(
                _listed(
                    child,
                    document,
                    versioned=versioned,
                    hit=hits.get(child.chunk_id) if from_es else None,
                )
            )
    return _page(items, page, pagesize, total)
