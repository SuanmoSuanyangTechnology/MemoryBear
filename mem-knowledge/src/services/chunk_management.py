"""分块管理、PG 提交与旧接口的索引等待。"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import uuid
from dataclasses import dataclass, replace
from itertools import batched

from elasticsearch import ApiError, TransportError
from sqlalchemy import String, any_, cast, func, or_, select
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.ext.asyncio import AsyncSession

from ..api.schemas.chunk import ChunkCreate, ChunkType, ChunkUpdate
from ..application.runtime import ProcessRuntime
from ..errors import KnowledgeError
from ..errors.mapping import map_text_embedding_error
from ..models.owned import Chunk, Document
from ..rag.models.chunk import DocumentChunk
from ..rag.retrieval.async_elasticsearch import AsyncChunkStore
from ..rag.retrieval.elasticsearch_queries import build_chunk_record_filter
from ..repositories import es_chunks
from ..repositories.chunks import (
    CHUNK_ORDER,
    REFERENCE_ONLY,
    ChunkData,
    Claim,
    InvalidChunk,
    allocate_sort_ids,
    change_chunk,
    check_relations,
    checked_text,
    chunk_rows,
    database_now,
    document_for_update,
    edit_batch_id,
    ensure_writable,
    insert_chunk,
    lease_chunks,
    retire,
    retry_failed,
    settle_count,
)
from . import chunk as legacy
from .chunk_indexing import index_interactive
from .chunk_online import prepare_edit
from .chunk_projection_batch import project_group

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class Mutation:
    chunk_id: str
    revision: int
    index_status: str
    chunk: dict
    claim: Claim | None = None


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


def _legacy_create_view(item: ChunkCreate, chunk: DocumentChunk) -> dict:
    # 0.5.9 直接返回创建时的分块，只有结构化问答携带 question 和 answer。
    if item.chunk_type == ChunkType.QA and isinstance(item.content, str):
        return chunk.model_dump(mode="json", exclude={"metadata": {"question", "answer"}})
    return chunk.model_dump(mode="json")


async def _has_dependents(db: AsyncSession, row: Chunk) -> bool:
    if row.chunk_type not in REFERENCE_ONLY:
        return False
    return await db.scalar(
        select(Chunk.chunk_id)
        .where(
            Chunk.document_id == row.document_id,
            Chunk.deleted.is_(False),
            or_(Chunk.parent_id == row.chunk_id, Chunk.source_chunk_id == row.chunk_id),
        )
        .limit(1)
    ) is not None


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
        if not versioned:
            # 旧版单条和批量均按文档模式校验，父子模式允许新增父块。
            for item in items:
                legacy.validate_chunk_create(snapshot.parent_child_mode, item)
        elif any(item.chunk_type == ChunkType.PARENT for item in items):
            raise _invalid("chunk_type")
        if len(items) > runtime.settings.max_chunk_batch_size:
            raise KnowledgeError.from_code(
                "KB_CHUNK_BATCH_LIMIT", params={"max_count": runtime.settings.max_chunk_batch_size}
            )
        if versioned:
            await asyncio.to_thread(
                legacy.validate_new_chunks, snapshot.configuration, items, batch=batch
            )

    historical_sort = await asyncio.to_thread(
        prepare_edit, runtime, snapshot.knowledge_id, snapshot.document_id, key=chunk_id,
        parents={item.parent_id for item in items or [] if item.parent_id},
        append=items is not None, deleting=items is None and payload is None,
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
        if not versioned and payload.is_qa and value.chunk_type in (None, "chunk"):
            # 旧版允许普通块改为问答。父子块和自动问答的来源关系不能被覆盖。
            value = replace(value, chunk_type="qa")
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
        if items is not None and snapshot.chunk_policy_pending:
            await legacy.confirm_pending_snapshot(db, snapshot)
        document = ensure_writable(
            await db.run_sync(document_for_update, snapshot.document_id, snapshot.knowledge_id)
        )
        try:
            if document.file_id != snapshot.file_id:
                raise KnowledgeError.from_code("KB_CONFLICT")
            references = []
            created: list[DocumentChunk] = []
            if items is not None:
                # 首次解析期间新增的块随本轮保留。重新解析仍按整篇替换。
                keep_in_batch = document.last_completed_batch_id is None
                sort_id = max(historical_sort, await db.run_sync(allocate_sort_ids, document))
                created = legacy.build_new_chunks(snapshot, items, current_sort_id=sort_id)
                data = [
                    replace(ChunkData.from_document_chunk(chunk), status=int(document.status == 1))
                    for chunk in created
                ]
                for value in data:
                    references.extend(await db.run_sync(check_relations, document, value))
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
                        keep_in_batch = False
                        rows = [previous]
            else:
                row = await db.get(Chunk, (snapshot.document_id, chunk_id))
                if (
                    row is None
                    or row.knowledge_id != snapshot.knowledge_id
                    or (row.deleted and (payload is not None or row.index_status == "done"))
                ):
                    raise KnowledgeError.from_code("KB_CHUNK_NOT_FOUND")
                keep_in_batch = row.batch_id == document.active_batch_id
                if payload is None:
                    if await _has_dependents(db, row):
                        raise KnowledgeError.from_code(
                            "KB_CONFLICT", diagnostic="dependent chunks still exist"
                        )
                    retire(row)
                else:
                    if row.revision != expected_revision:
                        raise KnowledgeError.from_code("KB_CONFLICT")
                    references = await db.run_sync(check_relations, document, value)
                    if not change_chunk(row, value):
                        retry_failed(row)
                        keep_in_batch = False
                rows = [row]
            if document.active_batch_id and keep_in_batch:
                # 随同用户写入保留父块或 QA 来源，不能被本轮替换或取消清理。
                edit_batch = edit_batch_id(document.active_batch_id)
                for row in [*rows, *references]:
                    row.batch_id = edit_batch
                    if row.index_status == "done":
                        settle_count(document, row)
            for row in rows:
                if row.index_status == "not_required":
                    settle_count(document, row)
            if not versioned and items is not None and create_identity is None:
                # 无幂等键的旧版新增在提交前领取新行，避免与后台争抢同一次写入。
                claims = lease_chunks(
                    rows, await db.scalar(select(database_now())),
                    max(
                        runtime.settings.kb_chunk_es_lease_seconds,
                        math.ceil(runtime.settings.kb_chunk_legacy_wait_seconds) + 1,
                    ),
                    runtime.settings.kb_chunk_es_max_attempts,
                )
                return [
                    Mutation(
                        row.chunk_id,
                        row.revision,
                        row.index_status,
                        _legacy_create_view(item, chunk),
                        claim,
                    )
                    for row, item, chunk, claim in zip(rows, items, created, claims, strict=True)
                ]
            # 未迁文档的局部变更不能把整篇标成已接管。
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
                        Chunk.chunk_id == any_(cast(list(waiting), ARRAY(String))),
                        Document.chunks_delete_requested_at.is_(None),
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


async def _withdraw_failed_creates(
    runtime: ProcessRuntime, claims: list[Claim],
) -> bool:
    """仅撤回本次未被修改或引用的新增，返回是否已全部撤回。"""
    first = claims[0]
    by_key = {claim.data.chunk_id: claim for claim in claims}
    withdrawn = True
    async with runtime.database.async_session() as db, db.begin():
        document = await db.run_sync(document_for_update, first.document_id, first.knowledge_id)
        if document is None or document.chunks_delete_requested_at is not None:
            return False
        rows = await db.scalars(
            chunk_rows(document.id).where(
                Chunk.chunk_id.in_(by_key.keys()), Chunk.deleted.is_(False),
            )
        )
        for row in rows:
            claim = by_key[row.chunk_id]
            if row.revision != claim.revision:
                withdrawn = False
                continue
            if await _has_dependents(db, row):
                # 并发新增的子块仍需父块。让后台立即接管失效请求留下的租约。
                withdrawn = False
                if row.lease_token == claim.token:
                    row.lease_expires_at = database_now()
                continue
            # 撤下可见性并递增修订，迟到的 ES 写入无法越过新版本的删除标记。
            retire(row)
            settle_count(document, row)
    return withdrawn


async def _index_legacy_creates(runtime: ProcessRuntime, claims: list[Claim]) -> None:
    try:
        async with asyncio.timeout(runtime.settings.kb_chunk_legacy_wait_seconds):
            confirmed = await asyncio.to_thread(
                project_group, runtime, claims, api_loop=asyncio.get_running_loop(),
            )
            if not confirmed:
                raise KnowledgeError.from_code("KB_CONFLICT")
    except (Exception, asyncio.CancelledError) as exc:
        withdrawn = await _withdraw_failed_creates(runtime, claims)
        if isinstance(exc, asyncio.CancelledError):
            raise
        if not withdrawn:
            raise KnowledgeError.from_code("KB_CONFLICT") from exc
        if isinstance(exc, (TimeoutError, ApiError, TransportError, RuntimeError)):
            logger.warning(
                "旧版新增分块索引未完成 document_id=%s size=%s cause=%s",
                claims[0].document_id, len(claims), type(exc).__name__,
            )
            raise KnowledgeError.from_code(
                "KB_SEARCH_UNAVAILABLE", http_status_override=503,
            ) from exc
        if not isinstance(exc, KnowledgeError):
            mapped = map_text_embedding_error(exc)
            if mapped is not None:
                raise mapped from exc
        raise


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
    if batch and versioned:
        return result
    claims = [item.claim for item in result if item.claim is not None]
    if claims:
        await _index_legacy_creates(runtime, claims)
        return [replace(item, index_status="done", claim=None) for item in result]
    loop = asyncio.get_running_loop()
    try:
        async with asyncio.timeout(runtime.settings.kb_chunk_legacy_wait_seconds):
            if result[0].index_status == "pending":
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


async def _chunk_document(db, snapshot: legacy.ChunkDocumentSnapshot) -> Document | None:
    return await db.scalar(
        select(Document).where(
            Document.id == snapshot.document_id,
            Document.kb_id == snapshot.knowledge_id,
            Document.chunks_delete_requested_at.is_(None),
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
    if runtime.settings.kb_chunk_read_from_es:
        stmt = _es_scope(snapshot)
        async for doc, data, rev, hit in es_chunks.scan(
            runtime, snapshot.knowledge_id, stmt, keys=[key], vectors=True
        ):
            if data.chunk_id == key:
                view = chunk_view(es_chunks.as_row(doc, data, rev, hit), doc, versioned=versioned)
                view["vector"] = hit["_source"].get("vector")
                view["metadata"]["score"] = hit.get("_score") if versioned else None
                return view
        raise KnowledgeError.from_code("KB_CHUNK_NOT_FOUND")
    async with runtime.database.async_session() as db:
        document = await _chunk_document(db, snapshot)
        row = await db.get(Chunk, (snapshot.document_id, key)) if document is not None else None
        if row is None or row.deleted or row.knowledge_id != snapshot.knowledge_id:
            raise KnowledgeError.from_code("KB_CHUNK_NOT_FOUND")
        view = chunk_view(row, document, versioned=versioned)
        reference_only = row.chunk_type in REFERENCE_ONLY
        revision = row.revision
    if not versioned:
        view["metadata"]["score"] = None
    if not reference_only and not versioned:
        try:
            hit = await _es_document(runtime, snapshot, key)
        except (ApiError, TransportError) as exc:
            logger.warning(
                "查询分块兼容投影失败 document_id=%s chunk_id=%s type=%s",
                snapshot.document_id,
                key,
                type(exc).__name__,
            )
            hit = None
        if hit is not None and hit["_source"].get("content_revision", 0) == revision:
            view["vector"] = hit["_source"].get("vector")
            view["metadata"]["score"] = hit.get("_score")
    return view


async def _analyze(client, index: str | None, text: str) -> set[str]:
    analysis = await client.indices.analyze(index=index, analyzer="ik_max_word", text=text)
    return {token["token"] for token in analysis["tokens"]}


async def _supplemental_matches(client, index, tokens, rows):
    """按批分析 引用块，不在数据库事务内等待 ES。"""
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
    """只保留排序与归属信息，正文仅为当页及 引用块加载。"""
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
            if kind in REFERENCE_ONLY or revision != indexed or (parents and kind != "child"):
                continue
            group = parent_id if parents else key
            scores[group] = max(score, scores.get(group, float("-inf")))

    # 迁移前残留的父块和来源块可能过期，始终按 PG 当前正文匹配。
    extra = (
        outer.with_only_columns(Chunk.chunk_id, Chunk.content)
        .where(Chunk.chunk_type.in_(REFERENCE_ONLY))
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


def _page(items: list, page: int, pagesize: int, total: int) -> dict:
    return {
        "items": items,
        "page": {
            "page": page,
            "pagesize": pagesize,
            "total": total,
            "hasnext": page * pagesize < total,
        },
    }


def _listed(row: Chunk, document: Document, *, versioned: bool) -> dict:
    view = chunk_view(row, document, versioned=versioned, qa_list=True)
    if not versioned:
        view["metadata"]["score"] = None
    return view


def _es_scope(snapshot):
    return es_chunks.scope(snapshot.knowledge_id, Document.id == snapshot.document_id)


async def _es_page(runtime, snapshot, page, pagesize, keywords, versioned):
    """按逻辑块分页。子块命中计入父块，回读该父块的全部子块。"""
    kb, stmt = snapshot.knowledge_id, _es_scope(snapshot)
    offset = (page - 1) * pagesize
    if not keywords and not snapshot.parent_child_mode:
        fast = await es_chunks.simple_page(runtime, kb, snapshot.document_id, offset, pagesize)
        if fast is not None:
            values, total = fast
            return _page([
                _listed(es_chunks.as_row(doc, data, rev, hit), doc, versioned=versioned)
                for doc, data, rev, hit in values
            ], page, pagesize, total)
    scores = {}
    order = {}
    async for _, data, _, hit in es_chunks.scan(runtime, kb, stmt, keywords=keywords):
        child = snapshot.parent_child_mode and data.chunk_type == "child"
        group = data.parent_id if child else data.chunk_id
        if not group:
            continue
        if group == data.chunk_id:
            order[group] = data.sort_id
        if keywords or group == data.chunk_id:
            score = float(hit.get("_score") or 0)
            scores[group] = max(score, scores.get(group, score))
    if snapshot.parent_child_mode and keywords:
        for part in batched(scores.keys() - order.keys(), 500):
            async for _, data, _, _ in es_chunks.scan(runtime, kb, stmt, keys=part):
                if data.chunk_type == "parent":
                    order[data.chunk_id] = data.sort_id
    keys = sorted(scores.keys() & order.keys(), key=lambda k: (-scores[k], order[k], k))
    selected = keys[offset:offset + pagesize]
    items = {}
    for part in batched(selected, 500):
        async for doc, data, rev, hit in es_chunks.scan(runtime, kb, stmt, keys=part):
            items[data.chunk_id] = _listed(
                es_chunks.as_row(doc, data, rev, hit), doc, versioned=versioned
            )
    if snapshot.parent_child_mode:
        for item in items.values():
            item["children"] = []
        for part in batched(items, 500):
            async for doc, data, rev, hit in es_chunks.scan(runtime, kb, stmt, parents=part):
                if data.chunk_type == "child" and data.parent_id in items:
                    items[data.parent_id]["children"].append(
                        _listed(es_chunks.as_row(doc, data, rev, hit), doc, versioned=versioned)
                    )
    return _page([items[k] for k in selected if k in items], page, pagesize, len(keys))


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
    if runtime.settings.kb_chunk_read_from_es:
        return await _es_page(runtime, snapshot, page, pagesize, keywords, versioned)
    async with runtime.database.async_session() as db:
        document = await _chunk_document(db, snapshot)
        if document is None:
            return _page([], page, pagesize, 0)
        stmt = chunk_rows(document.id).where(
            Chunk.knowledge_id == snapshot.knowledge_id,
            Chunk.deleted.is_(False),
        )
        has_parent = stmt.where(Chunk.chunk_type == "parent").exists()
        parents = snapshot.parent_child_mode and bool(await db.scalar(select(has_parent)))
        outer = stmt.where(Chunk.chunk_type == "parent") if parents else stmt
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
        document = await _chunk_document(db, snapshot)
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
            for part in batched((row.chunk_id for row in rows), 1000):
                children.extend(
                    await db.scalars(
                        stmt.where(Chunk.chunk_type == "child", Chunk.parent_id.in_(part)).order_by(
                            *CHUNK_ORDER
                        )
                    )
                )
        db.expunge_all()
    items = [
        _listed(row, document, versioned=versioned) for row in rows
    ]
    if parents and rows:
        by_parent = {row.chunk_id: view for row, view in zip(rows, items, strict=True)}
        for view in items:
            view["children"] = []
        for child in children:
            by_parent[child.parent_id]["children"].append(
                _listed(child, document, versioned=versioned)
            )
    return _page(items, page, pagesize, total)
