"""分块管理、PG 提交与旧接口的索引等待。"""

from __future__ import annotations

import asyncio
import json
import logging
import uuid
from dataclasses import dataclass, replace
from itertools import batched

from elasticsearch import ApiError, TransportError
from sqlalchemy import func, or_, select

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
    checked_text,
    chunk_rows,
    document_for_update,
    ensure_writable,
    insert_chunk,
    public_documents,
    retire,
    retry_failed,
    settle_count,
)
from . import chunk as legacy
from .chunk_indexing import index_interactive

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
    return KnowledgeError.from_code(
        "KB_CHUNK_FIELD_INVALID", params={"field_name": field}, diagnostic=f"field={field}"
    )


async def _mutate(
    runtime: ProcessRuntime,
    snapshot: legacy.ChunkDocumentSnapshot,
    *,
    versioned: bool,
    items: list[ChunkCreate] | None,
    chunk_id: str | None,
    payload: ChunkUpdate | None,
    batch: bool,
    create_identity: tuple[uuid.UUID, uuid.UUID] | None,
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

    if payload is not None:
        # 分词可能等待线程池。先读快照，提交时持文档锁复核，避免长时间占锁。
        async with runtime.database.async_session() as db:
            previous = await db.get(Chunk, (snapshot.document_id, chunk_id))
            if (
                previous is None
                or previous.deleted
                or previous.knowledge_id != snapshot.knowledge_id
            ):
                raise KnowledgeError.from_code("KB_CHUNK_NOT_FOUND")
            expected_revision = previous.revision
            value = ChunkData.from_row(previous)
        if value.chunk_type == "qa":
            if not payload.chunk_content.strip():
                raise _invalid("content.question")
            changes = payload.qa_metadata or {"question": payload.chunk_content}
        elif payload.qa_metadata:
            raise _invalid("content")
        else:
            changes = {}
        current = DocumentChunk(
            page_content=value.content,
            metadata={"chunk_type": value.chunk_type, "question": value.question},
        )
        if versioned:
            await asyncio.to_thread(
                legacy.validate_chunk_length,
                snapshot.configuration,
                payload.chunk_content,
                {**current.metadata, **changes},
                current=current,
            )
        try:
            value = replace(
                value,
                content=payload.chunk_content,
                question=checked_text(changes.get("question", value.question), "question"),
                answer=checked_text(changes.get("answer", value.answer), "answer"),
            )
        except InvalidChunk as exc:
            raise _invalid(exc.field) from exc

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
                if create_identity is None:
                    rows = [await db.run_sync(insert_chunk, document, value) for value in data]
                else:
                    actor_id, request_id = create_identity
                    key = uuid.uuid5(document.id, f"create:{actor_id}:{request_id}").hex
                    value = replace(data[0], chunk_id=key)
                    previous = await db.get(Chunk, (document.id, key))
                    if previous is None:
                        rows = [await db.run_sync(insert_chunk, document, value)]
                    else:
                        original = replace(value, sort_id=previous.sort_id)
                        if (previous.deleted or previous.knowledge_id != document.kb_id
                                or ChunkData.from_row(previous) != original):
                            raise KnowledgeError.from_code("KB_CONFLICT")
                        retry_failed(previous)
                        rows = [previous]
            else:
                row = await db.get(Chunk, (snapshot.document_id, chunk_id))
                if (
                    row is None
                    or row.knowledge_id != snapshot.knowledge_id
                    or (row.deleted and (payload is not None or row.index_status == "done"))
                ):
                    raise KnowledgeError.from_code("KB_CHUNK_NOT_FOUND")
                if payload is None:
                    if (
                        row.chunk_type in PG_ONLY
                        and await db.scalar(
                            select(Chunk.chunk_id)
                            .where(
                                Chunk.document_id == document.id,
                                Chunk.deleted.is_(False),
                                or_(
                                    Chunk.parent_id == row.chunk_id,
                                    Chunk.source_chunk_id == row.chunk_id,
                                ),
                            )
                            .limit(1)
                        )
                        is not None
                    ):
                        raise KnowledgeError.from_code(
                            "KB_CONFLICT", diagnostic="dependent chunks still exist"
                        )
                    retire(row)
                else:
                    if row.revision != expected_revision:
                        raise KnowledgeError.from_code("KB_CONFLICT")
                    await db.run_sync(check_relations, document, value)
                    if not change_chunk(row, value):
                        retry_failed(row)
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
        item.chunk_id: item.revision for item in mutations if item.index_status != "not_required"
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
                    )
                    .join(Document, Document.id == Chunk.document_id)
                    .where(
                        Chunk.document_id == document_id,
                        Chunk.chunk_id.in_(waiting),
                        Document.chunks_delete_requested_at.is_(None),
                        Document.active_batch_id.is_(None),
                    )
                )
            ).all()
        if len(rows) != len(waiting):
            raise KnowledgeError.from_code("KB_CONFLICT")
        for key, current, indexed, status, error in rows:
            revision = waiting[key]
            if current != revision:
                raise KnowledgeError.from_code("KB_CONFLICT")
            if status == "not_required" or (status == "done" and indexed == revision):
                waiting.pop(key)
            elif status == "failed":
                if error and error.startswith("{"):
                    cause = json.loads(error)
                    if cause.get("code") == "KB_CHUNK_MODEL_INPUT_RANGE":
                        raise KnowledgeError.from_code(cause["code"], params=cause["params"])
                raise KnowledgeError.from_code("KB_CHUNK_INDEX_UNCONFIRMED")
        if waiting:
            if asyncio.get_running_loop().time() >= deadline:
                raise KnowledgeError.from_code("KB_CHUNK_INDEX_UNCONFIRMED")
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
    create_identity: tuple[uuid.UUID, uuid.UUID] | None = None,
) -> list[Mutation]:
    result = await _mutate(
        runtime,
        snapshot,
        versioned=versioned,
        items=items,
        chunk_id=chunk_id,
        payload=payload,
        batch=batch,
        create_identity=create_identity,
    )
    if any(item.index_status == "not_required" for item in result):
        await legacy.dispatch_graph_best_effort(snapshot)
    if batch and versioned:
        return result
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(runtime.settings.kb_chunk_legacy_wait_seconds):
            if not batch and result[0].index_status == "pending":
                item = result[0]
                await asyncio.to_thread(
                    index_interactive,
                    runtime,
                    snapshot.document_id,
                    item.chunk_id,
                    item.revision,
                    loop,
                )
            await wait_indexed(runtime, snapshot.document_id, result)
    except TimeoutError as exc:
        raise KnowledgeError.from_code("KB_CHUNK_INDEX_UNCONFIRMED") from exc
    return [
        replace(item, index_status="done", chunk={**item.chunk, "index_status": "done"})
        if versioned and item.index_status != "not_required"
        else item
        for item in result
    ]


async def _ready_document(db, snapshot: legacy.ChunkDocumentSnapshot) -> Document | None:
    return await db.scalar(
        select(Document).where(
            Document.id == snapshot.document_id,
            Document.kb_id == snapshot.knowledge_id,
            *public_documents(),
        )
    )


def _body_query(snapshot: legacy.ChunkDocumentSnapshot, keys: tuple[str, ...]) -> dict:
    return {
        "bool": {
            "filter": [
                {"term": {"metadata.document_id": str(snapshot.document_id)}},
                {"term": {"metadata.knowledge_id": str(snapshot.knowledge_id)}},
                build_chunk_record_filter(),
                {
                    "bool": {
                        "should": [
                            {"terms": {"metadata.doc_id": keys}},
                            {"terms": {"chunk_id": keys}},
                        ],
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
    index = AsyncChunkStore(client, snapshot.knowledge_id, index_name=snapshot.index_name).index
    if not await client.indices.exists(index=index):
        return None
    response = await client.search(
        index=index,
        query=_body_query(snapshot, (key,)),
        size=10,
        allow_partial_search_results=False,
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
        revision = row.revision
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
        if hit is not None and hit["_source"].get("content_revision", 0) == revision:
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


async def _supplemental_matches(client, index, tokens, rows):
    """按批分析 PG 专属块，不在数据库事务内等待 ES。"""
    if not index:
        for key, body in rows:
            if tokens & await _analyze(client, index, body):
                yield key
        return
    response = await client.mtermvectors(
        index=index,
        docs=[
            {
                "doc": {"page_content": body},
                "fields": ["page_content"],
                "per_field_analyzer": {"page_content": "ik_max_word"},
                "field_statistics": False,
                "positions": False,
                "offsets": False,
                "term_statistics": False,
                "payloads": False,
            }
            for _, body in rows
        ],
    )
    for (key, _), item in zip(rows, response["docs"], strict=True):
        if item.get("error"):
            raise KnowledgeError.from_code("KB_SEARCH_UNAVAILABLE", http_status_override=503)
        terms = item.get("term_vectors", {}).get("page_content", {}).get("terms", {})
        if not tokens.isdisjoint(terms):
            yield key


async def _keyword_ids(runtime, snapshot, keywords, parents, stmt, outer):
    """只保留排序与归属信息，正文仅为当页及 PG 专属块加载。"""
    client = await runtime.elasticsearch.client()
    store = AsyncChunkStore(client, snapshot.knowledge_id, index_name=snapshot.index_name)
    hits = {}
    async for hit in store.iter_by_segment(
        document_id=str(snapshot.document_id),
        query=keywords,
        source_includes=["metadata.doc_id", "chunk_id", "unit_kind", "content_revision"],
    ):
        src = hit["_source"]
        key = _hit_id(src)
        if not key or src.get("unit_kind") not in {None, "chunk_record"}:
            continue
        value = (src.get("content_revision", 0), float(hit.get("_score") or 0))
        hits[key] = max(value, hits.get(key, value))

    scores = {}
    ids = stmt.with_only_columns(Chunk.chunk_id, Chunk.chunk_type, Chunk.parent_id, Chunk.revision)
    for part in batched(hits, 1000):
        async with runtime.database.async_session() as db:
            matches = (
                await db.execute(
                    ids.where(
                        Chunk.chunk_id.in_(part),
                        Chunk.index_status == "done",
                        Chunk.indexed_revision == Chunk.revision,
                    )
                )
            ).all()
        for key, kind, parent_id, revision in matches:
            indexed, score = hits[key]
            if kind in PG_ONLY or revision != indexed:
                continue
            group = parent_id if parents and kind == "child" else key
            scores[group] = max(score, scores.get(group, float("-inf")))

    # 迁移前残留的父块和来源块可能过期，始终按 PG 当前正文匹配。
    extra = (
        outer.with_only_columns(Chunk.chunk_id, Chunk.content)
        .where(Chunk.chunk_type.in_(PG_ONLY))
        .order_by(Chunk.chunk_id)
    )
    last_key = None
    tokens = None
    index = None
    while True:
        query = extra if last_key is None else extra.where(Chunk.chunk_id > last_key)
        async with runtime.database.async_session() as db:
            rows = (await db.execute(query.limit(64))).all()
        if not rows:
            break
        if tokens is None:
            index = store.index if await client.indices.exists(index=store.index) else None
            tokens = await _analyze(client, index, keywords)
        if not tokens:
            break
        async for key in _supplemental_matches(client, index, tokens, rows):
            scores.setdefault(key, float("-inf"))
        last_key = rows[-1][0]
        if len(rows) < 64:
            break

    ordering = []
    async with runtime.database.async_session() as db:
        for part in batched(scores, 1000):
            ordering.extend(
                (
                    await db.execute(
                        outer.with_only_columns(Chunk.chunk_id, Chunk.sort_id).where(
                            Chunk.chunk_id.in_(part)
                        )
                    )
                ).all()
            )
    ordering.sort(key=lambda pair: (-scores[pair[0]], pair[1], pair[0]))
    return [key for key, _ in ordering]


async def _compatibility_hits(runtime, snapshot, rows):
    relevant = [row.chunk_id for row in rows if row.chunk_type not in PG_ONLY]
    if not relevant:
        return {}
    client = await runtime.elasticsearch.client()
    index = AsyncChunkStore(client, snapshot.knowledge_id, index_name=snapshot.index_name).index
    if not await client.indices.exists(index=index):
        return {}
    hits = {}
    for part in batched(relevant, 500):
        result = await client.search(
            index=index,
            query=_body_query(snapshot, part),
            size=len(part) * 2,
            allow_partial_search_results=False,
            source_includes=["page_content", "metadata.doc_id", "chunk_id", "content_revision"],
        )
        for hit in result["hits"]["hits"]:
            src = hit["_source"]
            key = _hit_id(src)
            if key not in hits or src.get("content_revision", -1) > hits[key]["_source"].get(
                "content_revision", -1
            ):
                hits[key] = hit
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
    if (
        hit
        and hit["_source"].get("page_content") is not None
        and hit["_source"].get("content_revision", 0) == row.revision
        and row.chunk_type not in PG_ONLY
        and row.chunk_type != "qa"
    ):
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
        # 存量父子文档可能同时有独立普通块。子块归到父块，独立块保留自身 ID。
        outer = stmt.where(Chunk.chunk_type.is_distinct_from("child")) if parents else stmt
    keys = None
    if keywords:
        try:
            ordered = await _keyword_ids(runtime, snapshot, keywords, parents, stmt, outer)
        except (ApiError, TransportError) as exc:
            raise KnowledgeError.from_code(
                "KB_SEARCH_UNAVAILABLE", http_status_override=503
            ) from exc
        total = len(ordered)
        keys = ordered[offset : offset + pagesize]
    async with runtime.database.async_session() as db:
        document = await _ready_document(db, snapshot)
        if document is None:
            return _page([], page, pagesize, 0)
        if keys is None:
            total = await db.scalar(select(func.count()).select_from(outer.subquery()))
            rows = list(
                await db.scalars(outer.order_by(*CHUNK_ORDER).offset(offset).limit(pagesize))
            )
        else:
            by_id = {}
            for part in batched(keys, 1000):
                by_id.update(
                    {
                        row.chunk_id: row
                        for row in await db.scalars(outer.where(Chunk.chunk_id.in_(part)))
                    }
                )
            rows = [by_id[key] for key in keys if key in by_id]
        children = []
        if parents and rows:
            parent_ids = (row.chunk_id for row in rows if row.chunk_type == "parent")
            for part in batched(parent_ids, 1000):
                children.extend(
                    await db.scalars(
                        stmt.where(Chunk.chunk_type == "child", Chunk.parent_id.in_(part)).order_by(
                            *CHUNK_ORDER
                        )
                    )
                )
        db.expunge_all()
    if from_es:
        hits = await _compatibility_hits(runtime, snapshot, [*rows, *children])
    items = [
        _listed(row, document, versioned=versioned, hit=hits.get(row.chunk_id)) for row in rows
    ]
    if parents and rows:
        by_parent = {
            row.chunk_id: view
            for row, view in zip(rows, items, strict=True)
            if row.chunk_type == "parent"
        }
        for view in items:
            view["children"] = []
        for child in children:
            by_parent[child.parent_id]["children"].append(
                _listed(child, document, versioned=versioned, hit=hits.get(child.chunk_id))
            )
    return _page(items, page, pagesize, total)
