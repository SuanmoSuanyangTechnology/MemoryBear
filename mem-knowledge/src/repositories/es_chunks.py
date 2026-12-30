"""ES 读源的逻辑分块。正文、排序与集合来自当前索引，PG 负责归属和写入可见性。"""

from __future__ import annotations

import uuid
from dataclasses import asdict
from itertools import batched

from elasticsearch import ApiError, TransportError
from sqlalchemy import select, tuple_
from sqlalchemy.orm import lazyload

from ..errors import KnowledgeError
from ..models.owned import Chunk, Document, Knowledge
from ..rag.models.chunk import DocumentChunk
from ..rag.retrieval.async_elasticsearch import AsyncChunkStore, collection_name_for_knowledge
from ..rag.retrieval.elasticsearch_queries import build_chunk_record_filter
from ..rag.vdb.snapshot import require_complete
from .chunks import ChunkData, InvalidChunk, integer_field, public_documents


def scope(kb, *conditions):
    return (
        select(Document)
        .options(lazyload("*"))
        .join(Knowledge, Knowledge.id == Document.kb_id)
        .where(
            Knowledge.id == kb,
            Knowledge.status == 1,
            Document.chunks_delete_requested_at.is_(None),
            *conditions,
        )
    )


def _terms(fields, values):
    return {
        "bool": {
            "minimum_should_match": 1,
            "should": [{"terms": {field: list(values)}} for field in fields],
        }
    }


async def _hits(client, index, query, keywords, *, vectors=False):
    opened = await client.open_point_in_time(
        index=index, keep_alive="2m", allow_partial_search_results=False
    )
    pit = opened["id"]
    try:
        require_complete(opened, "chunk_open")
        sort = [*AsyncChunkStore.segment_sort(True, query=keywords), "_shard_doc"]
        after = None
        while True:
            response = await client.search(
                pit={"id": pit, "keep_alive": "2m"},
                query=query,
                sort=sort,
                size=500,
                search_after=after,
                source_excludes=None if vectors else ["vector"],
                allow_partial_search_results=False,
                track_total_hits=False,
            )
            pit = response.get("pit_id", pit)
            require_complete(response, "chunk_search")
            hits = response["hits"]["hits"]
            if not hits:
                break
            yield hits
            cursor = hits[-1]["sort"]
            if cursor == after:
                raise RuntimeError("分块分页游标未前进")
            after = cursor
            if len(hits) < 500:
                break
    finally:
        await client.close_point_in_time(id=pit)


def _logical(hit, kb, docs):
    src = hit["_source"]
    meta = dict(src.get("metadata") or {})
    doc = docs.get(uuid.UUID(str(meta["document_id"])))
    if (
        doc is None
        or meta.get("knowledge_id") != str(kb)
        or meta.get("file_id") not in (None, str(doc.file_id))
        or src.get("projection_deleted")
        or src.get("unit_kind") not in (None, "chunk_record")
    ):
        return None
    key = src.get("chunk_id", meta.get("doc_id"))
    if not key or meta.get("doc_id", key) != key:
        raise InvalidChunk("chunk_id")
    meta["doc_id"] = key
    meta.setdefault("status", 0)
    if "pending_status" in src:
        meta["status"] = src["pending_status"]
    # 历史 QA 的单条编辑写顶层问题和答案。迁移审计另行隔离冲突。
    for field in ("chunk_type", "parent_id", "source_chunk_id", "question", "answer"):
        if field in src:
            meta[field] = src[field]
    data = ChunkData.from_document_chunk(
        DocumentChunk(page_content=src["page_content"], metadata=meta)
    )
    return doc, data, integer_field(src.get("content_revision", 0), "content_revision"), hit


async def _visible_page(runtime, kb, stmt, index, hits, *, enabled):
    ids = {uuid.UUID(str(h["_source"]["metadata"]["document_id"])) for h in hits}
    async with runtime.database.async_session() as db:
        # 网络请求后复查文档有效性，避免把旧 PIT 中刚删除、换绑或换批的内容返回。
        rows = (
            await db.execute(
                stmt.add_columns(Knowledge.chunk_index_name).where(Document.id.in_(ids))
            )
        ).all()
        docs = {
            doc.id: doc
            for doc, name in rows
            if (name or collection_name_for_knowledge(kb)) == index
        }
        candidates = [v for h in hits if (v := _logical(h, kb, docs))]
        if not candidates:
            return
        keys = [(doc.id, data.chunk_id) for doc, data, _, _ in candidates]
        facts = {
            (r.document_id, r.chunk_id): r
            for r in await db.execute(
                select(
                    Chunk.document_id,
                    Chunk.chunk_id,
                    Chunk.deleted,
                    Chunk.status,
                    Chunk.is_enabled,
                    Chunk.revision,
                    Chunk.index_status,
                    Chunk.indexed_revision,
                ).where(
                    Chunk.knowledge_id == kb, tuple_(Chunk.document_id, Chunk.chunk_id).in_(keys)
                )
            )
        }
        db.expunge_all()
    for doc, data, rev, hit in candidates:
        fact = facts.get((doc.id, data.chunk_id))
        if fact is None:
            if rev != 0 or doc.chunks_initialized or doc.last_completed_batch_id:
                continue
        elif (
            fact.deleted
            or fact.revision != rev
            or (
                enabled
                and (
                    not fact.status
                    or not fact.is_enabled
                    or fact.index_status != "done"
                    or fact.indexed_revision != rev
                )
            )
        ):
            continue
        if enabled and not (data.is_enabled and data.status == 1):
            continue
        if "pending_status" in hit["_source"] and (enabled or fact is None):
            continue
        hit["index_status"] = fact.index_status if fact else "done"
        yield doc, data, rev, hit


async def scan(
    runtime,
    kb,
    stmt,
    *,
    keys=None,
    keywords=None,
    parents=None,
    enabled=False,
    qa_only=False,
    vectors=False,
):
    """按页限定文档和块，不要求旧文档预先拥有任何 PG 分块。"""
    if keys is not None and not keys:
        return
    async with runtime.database.async_session() as db:
        ids = list(await db.scalars(stmt.with_only_columns(Document.id)))
        if not ids:
            return
        index = await db.scalar(select(Knowledge.chunk_index_name).where(Knowledge.id == kb))
    index = index or collection_name_for_knowledge(kb)
    try:
        client = await runtime.elasticsearch.client()
        if not await client.indices.exists(index=index):
            return
        seen = set()
        for part in batched(ids, 500):
            query = AsyncChunkStore.build_segment_query(None, keywords, None, None)
            clauses = query["bool"]
            filters = clauses["filter"] = [
                {"terms": {"metadata.document_id": list(map(str, part))}},
                {"term": {"metadata.knowledge_id": str(kb)}},
                build_chunk_record_filter(),
            ]
            clauses["must_not"] = [{"term": {"projection_deleted": True}}]
            if keys is not None:
                filters.append(_terms(("metadata.doc_id", "chunk_id"), keys))
            if parents is not None:
                filters.append(_terms(("metadata.parent_id", "parent_id"), parents))
            if qa_only:
                filters.append(_terms(("metadata.chunk_type", "chunk_type"), ["qa"]))
            async for hits in _hits(client, index, query, keywords, vectors=vectors):
                async for doc, data, rev, hit in _visible_page(
                    runtime, kb, stmt, index, hits, enabled=enabled
                ):
                    identity = doc.id, data.chunk_id
                    if identity in seen:
                        continue
                    seen.add(identity)
                    yield doc, data, rev, hit
    except (ApiError, TransportError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        raise KnowledgeError.from_code("KB_SEARCH_UNAVAILABLE", http_status_override=503) from exc


async def matching_records(runtime, kb, keys, *, ids=None, names=None, require_complete_doc=False):
    stmt = scope(kb, Document.status == 1)
    if require_complete_doc:
        stmt = stmt.where(*public_documents())
    if ids is not None:
        stmt = stmt.where(Document.id.in_(ids))
    if names:
        stmt = stmt.where(Document.file_name.in_(names))
    result = {}
    for part in batched(keys, 500):
        async for doc, data, rev, _ in scan(runtime, kb, stmt, keys=part, enabled=True):
            entry = data.as_document_chunk(doc)
            entry.metadata["_pg_revision"] = rev
            result[(kb, doc.id, data.chunk_id)] = entry
    return result


def as_row(doc, data, revision, hit):
    """复用接口响应模型，不将 ES 记录附加到 ORM 会话。"""
    return Chunk(
        document_id=doc.id,
        knowledge_id=doc.kb_id,
        revision=revision,
        indexed_revision=revision,
        index_status=hit["index_status"],
        **asdict(data),
    )


async def simple_page(runtime, kb, doc_id, offset, size):
    """普通分页只取一页。计数不一致、迁移混合写入或深分页再做完整归并。"""
    if offset + size > 10_000:
        return None
    stmt = scope(kb, Document.id == doc_id)
    async with runtime.database.async_session() as db:
        source = (await db.execute(stmt.add_columns(Knowledge.chunk_index_name))).first()
        if source is None:
            return [], 0
        document, name = source
        expected = document.chunk_num
        index = name or collection_name_for_knowledge(kb)
        if await db.scalar(
            select(Chunk.chunk_id)
            .where(Chunk.document_id == doc_id, Chunk.index_status != "done")
            .limit(1)
        ):
            return None
    try:
        client = await runtime.elasticsearch.client()
        if not await client.indices.exists(index=index):
            return [], 0
        result = await client.search(
            index=index,
            query={
                "bool": {
                    "filter": [
                        {"term": {"metadata.knowledge_id": str(kb)}},
                        {"term": {"metadata.document_id": str(doc_id)}},
                        build_chunk_record_filter(),
                    ],
                    "must_not": [{"term": {"projection_deleted": True}}],
                }
            },
            sort=AsyncChunkStore.segment_sort(True),
            from_=offset,
            size=size,
            source_excludes=["vector"],
            allow_partial_search_results=False,
            track_total_hits=True,
        )
        require_complete(result, "chunk_page")
        total = result["hits"]["total"]["value"]
        if total != expected:
            return None
        hits = result["hits"]["hits"]
        if not hits:
            return [], total
        page = [item async for item in _visible_page(runtime, kb, stmt, index, hits, enabled=False)]
        if len({v.chunk_id for _, v, _, _ in page}) != len(hits):
            return None
        return page, total
    except (ApiError, TransportError, ValueError, KeyError, TypeError, RuntimeError) as exc:
        raise KnowledgeError.from_code("KB_SEARCH_UNAVAILABLE", http_status_override=503) from exc
