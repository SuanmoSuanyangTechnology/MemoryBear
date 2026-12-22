"""内部源材料和召回引用共用一个读源。"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import and_, or_, select, tuple_

from ..models.owned import Chunk, Document, WikiDocumentState
from ..rag.models.chunk import DocumentChunk
from . import es_chunks
from .chunks import CHUNK_ORDER, ChunkData, public_documents


def _uuid(value: object) -> uuid.UUID | None:
    try:
        return uuid.UUID(str(value))
    except ValueError:
        return None


async def read_source_chunks(
    runtime,
    kb_id: str,
    document_id: str,
    *,
    wiki_delivery: Mapping[str, Any] | None = None,
    source_batch: str | None = None,
) -> list[DocumentChunk] | None:
    kb, doc = uuid.UUID(kb_id), uuid.UUID(document_id)
    ready = and_(*public_documents())
    internal = (
        Document.active_batch_id.is_(None),
        Document.chunks_initialized.is_(True) | runtime.settings.kb_chunk_read_from_es,
        Document.run != 2,
    )
    stmt = select(Document, Chunk).outerjoin(
        Chunk,
        and_(
            Chunk.document_id == Document.id,
            Chunk.knowledge_id == Document.kb_id,
            Chunk.deleted.is_(False),
            Chunk.status == 1,
            Chunk.is_enabled.is_(True),
        ),
    )
    if wiki_delivery is not None:
        stmt = stmt.join(WikiDocumentState, WikiDocumentState.document_id == Document.id)
        # 版本、任务和文档均来自私有的 Wiki 投递；旧文档沿用已持久化的 source_ready。
        ready = and_(
            *internal,
            WikiDocumentState.source_ready.is_(True),
            WikiDocumentState.requested_version == wiki_delivery["requested_version"],
            or_(
                Document.last_completed_batch_id.is_(None),
                WikiDocumentState.source_task_id.is_(None),
                Document.last_completed_batch_id == _wiki_batch("parse"),
                Document.last_completed_batch_id == _wiki_batch("qa"),
            ),
        )
    if source_batch is not None:
        ready = and_(*internal, Document.last_completed_batch_id == source_batch)
    if runtime.settings.kb_chunk_read_from_es:
        source = es_chunks.scope(kb, Document.id == doc, Document.status == 1, ready)
        if wiki_delivery is not None:
            source = source.join(
                WikiDocumentState, WikiDocumentState.document_id == Document.id
            )
        values = [
            data.as_document_chunk(document)
            async for document, data, _, _ in es_chunks.scan(runtime, kb, source, enabled=True)
        ]
        async with runtime.database.async_session() as db:
            if await db.scalar(source.with_only_columns(Document.id)) is None:
                return None
        return values
    stmt = stmt.where(
        Document.id == doc,
        Document.kb_id == kb,
        Document.status == 1,
        Document.chunks_delete_requested_at.is_(None),
        ready,
    ).order_by(*CHUNK_ORDER)
    async with runtime.database.async_session() as db:
        rows = (await db.execute(stmt)).all()
        if not rows:
            return None
        return [
            ChunkData.from_row(row).as_document_chunk(document)
            for document, row in rows
            if row is not None
        ]


def _wiki_batch(kind: str):
    return kind + ":" + WikiDocumentState.source_task_id


async def ready_document_ids(
    runtime,
    kb_id: uuid.UUID,
    selected: Sequence[str] | None = None,
    file_names: Sequence[str] | None = None,
) -> list[str]:
    stmt = select(Document.id).where(
        Document.kb_id == kb_id, Document.status == 1, Document.chunks_delete_requested_at.is_(None)
    )
    if file_names:
        stmt = stmt.where(Document.file_name.in_(file_names))
    if selected is not None:
        stmt = stmt.where(Document.id.in_(id_ for value in selected if (id_ := _uuid(value))))
    async with runtime.database.async_session() as db:
        return [str(value) for value in await db.scalars(stmt)]


async def visible_records(runtime, identities: set[tuple[uuid.UUID, uuid.UUID, str]]) -> dict:
    if not identities:
        return {}
    if runtime.settings.kb_chunk_read_from_es:
        records = {}
        for kb in {k[0] for k in identities}:
            keys = {k for k in identities if k[0] == kb}
            found = await es_chunks.matching_records(
                runtime, kb, {k[2] for k in keys}, ids={k[1] for k in keys}
            )
            records.update({k: found[k] for k in keys if k in found})
        return records
    stmt = (
        select(Chunk, Document)
        .join(Document, Document.id == Chunk.document_id)
        .where(
            tuple_(Chunk.knowledge_id, Chunk.document_id, Chunk.chunk_id).in_(identities),
            Chunk.knowledge_id == Document.kb_id,
            Chunk.deleted.is_(False),
            Chunk.status == 1,
            Chunk.is_enabled.is_(True),
            or_(Chunk.index_status == "not_required",
                and_(Chunk.index_status == "done", Chunk.indexed_revision == Chunk.revision)),
            Document.status == 1,
            Document.chunks_delete_requested_at.is_(None),
        )
    )
    async with runtime.database.async_session() as db:
        records = {}
        for row, document in (await db.execute(stmt)).all():
            entry = ChunkData.from_row(row).as_document_chunk(document)
            entry.metadata["_pg_revision"] = row.revision
            records[(row.knowledge_id, row.document_id, row.chunk_id)] = entry
        return records


def scoped_identity(chunk: DocumentChunk, kb: uuid.UUID, key: str | None = None):
    doc = _uuid(chunk.metadata.get("document_id"))
    chunk_id = key or chunk.metadata.get("doc_id") or chunk.metadata.get("_chunk_id")
    return (kb, doc, str(chunk_id)) if doc and chunk_id else None


async def graph_sources(runtime, kb_id, source_chunk_ids, allowed_document_ids, file_names):
    kb = uuid.UUID(kb_id)
    if runtime.settings.kb_chunk_read_from_es:
        docs = None if allowed_document_ids is None else [
            doc for value in allowed_document_ids if (doc := _uuid(value))
        ]
        found = await es_chunks.matching_records(
            runtime, kb, source_chunk_ids, ids=docs, names=file_names, require_complete_doc=True,
        )
        for entry in found.values():
            entry.metadata.pop("_pg_revision", None)
        return sorted(found.values(), key=lambda e: (
            e.metadata["document_id"], e.metadata["sort_id"], e.metadata["doc_id"]
        ))
    stmt = (
        select(Chunk, Document)
        .join(Document, Document.id == Chunk.document_id)
        .where(
            Chunk.knowledge_id == kb,
            Document.kb_id == kb,
            Chunk.chunk_id.in_(source_chunk_ids),
            Chunk.deleted.is_(False),
            Chunk.status == 1,
            Chunk.is_enabled.is_(True),
            or_(Chunk.index_status == "not_required",
                and_(Chunk.index_status == "done", Chunk.indexed_revision == Chunk.revision)),
            Document.status == 1,
            *public_documents(),
        )
        .order_by(Chunk.document_id, *CHUNK_ORDER)
    )
    if allowed_document_ids is not None:
        stmt = stmt.where(
            Document.id.in_(doc for value in allowed_document_ids if (doc := _uuid(value)))
        )
    if file_names:
        stmt = stmt.where(Document.file_name.in_(file_names))
    async with runtime.database.async_session() as db:
        return [
            ChunkData.from_row(row).as_document_chunk(document)
            for row, document in (await db.execute(stmt)).all()
        ]


def current_hit(chunk, kb, records):
    row = records.get(scoped_identity(chunk, kb))
    if row is None:
        return False
    revision = chunk.metadata.get("_index_revision", chunk.metadata.get("_pg_revision"))
    return revision is None or revision == row.metadata["_pg_revision"]


def return_reference(chunk):
    meta = chunk.metadata or {}
    if meta.get("chunk_type") == "child":
        return meta.get("parent_id")
    if meta.get("chunk_type") == "qa":
        return meta.get("source_chunk_id")
    return None


async def resolve_references(runtime, chunks, on_match=None):
    """命中子块或自动 QA 后在同库、同文档内回查；独立 QA 保留问答。"""
    refs = {}
    for chunk in chunks:
        ref = return_reference(chunk)
        if not ref:
            continue
        kb = _uuid(chunk.metadata.get("knowledge_id"))
        if kb and (key := scoped_identity(chunk, kb, ref)):
            refs[id(chunk)] = key
            if on_match:
                on_match(key, chunk)
    if not refs:
        return chunks
    values = await visible_records(runtime, set(refs.values()))
    result, seen = [], set()
    for chunk in chunks:
        key = refs.get(id(chunk))
        if key is None:
            if not return_reference(chunk):
                result.append(chunk)
            continue
        ref = values.get(key)
        kind = "parent" if chunk.metadata.get("chunk_type") == "child" else "source"
        if key not in seen and ref is not None and ref.metadata.get("chunk_type") == kind:
            seen.add(key)
            item = ref.model_copy(deep=True)
            item.metadata["score"] = chunk.metadata.get("score")
            result.append(item)
    return result


async def deleting_sources(runtime, knowledge_ids):
    async with runtime.database.async_session() as db:
        ids = await db.scalars(select(Document.id).where(
            Document.kb_id.in_(knowledge_ids),
            Document.chunks_delete_requested_at.is_not(None),
        ))
        return tuple(str(doc_id) for doc_id in ids)
