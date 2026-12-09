"""内部源材料及召回关系的 PG 读取。"""

from __future__ import annotations

import uuid
from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy import and_, or_, select, tuple_

from ..models.owned import Chunk, Document, WikiDocumentState
from ..rag.models.chunk import DocumentChunk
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
        Document.chunks_initialized.is_(True),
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
) -> list[str]:
    stmt = select(Document.id).where(
        Document.kb_id == kb_id, Document.status == 1, *public_documents()
    )
    if selected is not None:
        stmt = stmt.where(Document.id.in_(id_ for value in selected if (id_ := _uuid(value))))
    async with runtime.database.async_session() as db:
        return [str(value) for value in await db.scalars(stmt)]


async def visible_records(runtime, identities: set[tuple[uuid.UUID, uuid.UUID, str]]) -> dict:
    if not identities:
        return {}
    stmt = (
        select(Chunk, Document)
        .join(Document, Document.id == Chunk.document_id)
        .where(
            tuple_(Chunk.knowledge_id, Chunk.document_id, Chunk.chunk_id).in_(identities),
            Chunk.knowledge_id == Document.kb_id,
            Chunk.deleted.is_(False),
            Chunk.status == 1,
            Chunk.is_enabled.is_(True),
            Document.status == 1,
            *public_documents(),
        )
    )
    async with runtime.database.async_session() as db:
        return {
            (row.knowledge_id, row.document_id, row.chunk_id): ChunkData.from_row(
                row
            ).as_document_chunk(document)
            for row, document in (await db.execute(stmt)).all()
        }


def scoped_identity(chunk: DocumentChunk, kb: uuid.UUID, key: str | None = None):
    doc = _uuid(chunk.metadata.get("document_id"))
    chunk_id = key or chunk.metadata.get("doc_id") or chunk.metadata.get("_chunk_id")
    return (kb, doc, str(chunk_id)) if doc and chunk_id else None


async def graph_sources(runtime, kb_id, source_chunk_ids, allowed_document_ids, file_names):
    kb = uuid.UUID(kb_id)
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
