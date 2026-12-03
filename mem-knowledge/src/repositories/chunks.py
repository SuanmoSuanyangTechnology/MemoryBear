"""在 PG 事务中保存逻辑分块和待写入的搜索投影。"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from typing import Any

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session

from ..errors import KnowledgeError
from ..models.owned import ChunkWrite, Document, KnowledgeChunk
from ..rag.models.chunk import DocumentChunk
from ..utils.datetime_utils import utcnow_naive


def validate_metadata(value: Any) -> None:
    if isinstance(value, str) and "\x00" in value:
        raise KnowledgeError.from_code("KB_VALIDATION_ERROR", http_status_override=422)
    if isinstance(value, dict):
        for key, item in value.items():
            validate_metadata(key)
            validate_metadata(item)
    elif isinstance(value, list):
        for item in value:
            validate_metadata(item)


def select_chunks(kb_id: uuid.UUID, document_id: uuid.UUID):
    return select(KnowledgeChunk).where(
        KnowledgeChunk.knowledge_id == kb_id,
        KnowledgeChunk.document_id == document_id,
        ~KnowledgeChunk.deleted,
    )


def as_chunk(row: KnowledgeChunk, *, listing: bool = False) -> DocumentChunk:
    meta = {**row.meta, "score": None}
    content = row.content
    if listing and meta.get("chunk_type") == "qa":
        content = f"question: {meta.get('question', '')}\nanswer: {meta.get('answer', '')}"
    return DocumentChunk(
        page_content=content, vector=None if listing else row.vector, metadata=meta
    )


def register(db: Session, operation: dict[str, Any]) -> None:
    doc_id = uuid.UUID(operation["document_id"])
    kb_id = uuid.UUID(operation["knowledge_id"])
    exists = db.scalar(
        select(Document.id)
        .where(Document.id == doc_id, Document.kb_id == kb_id)
        .with_for_update(read=True, key_share=True)
    )
    if exists is None:
        raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
    db.execute(
        insert(ChunkWrite)
        .values(
            id=uuid.UUID(operation["id"]),
            document_id=doc_id,
            status="pending",
            payload=operation,
            updated_at=utcnow_naive(),
        )
        .on_conflict_do_nothing(index_elements=["id"])
    )


def _retire(row: KnowledgeChunk) -> None:
    row.revision += 1
    row.deleted = True
    row.content = ""
    row.meta = {}
    row.vector = None
    row.updated_at = utcnow_naive()


def apply(
    db: Session,
    operation: ChunkWrite,
    document: Document,
    actions: Iterable[dict[str, Any]],
) -> None:
    """变更分块、计数和可重放投影共用一个事务。"""

    payload = operation.payload
    kb_id, doc_id, kind = document.kb_id, document.id, payload["kind"]
    chunks = payload["chunks"]
    incoming = {item["metadata"]["doc_id"]: item for item in chunks}
    if len(chunks) != len(incoming):
        raise KnowledgeError.from_code("KB_VALIDATION_ERROR", http_status_override=422)
    stmt = select(KnowledgeChunk).where(KnowledgeChunk.document_id == doc_id)
    if kind == "replace":
        stmt = stmt.where(~KnowledgeChunk.deleted | KnowledgeChunk.chunk_id.in_(incoming))
    else:
        stmt = stmt.where(KnowledgeChunk.chunk_id.in_(incoming))
    rows = {row.chunk_id: row for row in db.scalars(stmt)}
    targets: dict[str, int] = {}
    if kind == "replace":
        for key, row in rows.items():
            if key not in incoming and not row.deleted:
                _retire(row)
                targets[key] = row.revision

    latest = 0
    if kind == "add":
        latest = (
            db.scalar(
                select(func.max(KnowledgeChunk.sort_id)).where(
                    KnowledgeChunk.document_id == doc_id, ~KnowledgeChunk.deleted
                )
            )
            or 0
        )
    delta = 0
    now = utcnow_naive()
    for key, item in incoming.items():
        row = rows.get(key)
        if kind in {"edit", "delete", "cancel"} and (row is None or row.deleted):
            if kind == "cancel":
                continue
            raise KnowledgeError.from_code("KB_CHUNK_NOT_FOUND")
        if kind in {"delete", "cancel"}:
            chunk_type = row.meta.get("chunk_type")
            counted = chunk_type != "parent" and not (
                chunk_type == "qa" and row.meta.get("source_chunk_id")
            )
            if kind == "delete" or counted:
                delta -= 1
            _retire(row)
            targets[key] = row.revision
            continue

        if kind == "add" and row is not None:
            raise KnowledgeError.from_code("KB_CONFLICT", http_status_override=409)
        if kind == "edit":
            meta = {**row.meta, **payload["meta_patch"]}
            sort_id = row.sort_id
        else:
            meta = dict(item["metadata"])
            sort_id = meta.get("sort_id", 0) if kind == "replace" else latest + 1
        latest = max(latest, sort_id)
        meta.update(
            doc_id=key,
            document_id=str(doc_id),
            knowledge_id=str(kb_id),
            sort_id=sort_id,
            status=document.status if meta.get("is_enabled", True) else 0,
        )
        meta.pop("score", None)
        validate_metadata(meta)
        if row is None:
            row = KnowledgeChunk(
                document_id=doc_id,
                chunk_id=key,
                knowledge_id=kb_id,
                revision=0,
            )
            db.add(row)
            rows[key] = row
            delta += 1
        else:
            row.revision += 1
        row.content = item["page_content"]
        row.meta = meta
        row.sort_id = sort_id
        row.deleted = False
        row.vector = None
        row.updated_at = now
        targets[key] = row.revision

    projection = []
    for action in actions:
        source = action["_source"]
        key = source.get("chunk_id") or source["metadata"]["doc_id"]
        row = rows[key]
        source["metadata"] = {**source["metadata"], **row.meta}
        source["metadata"].pop("score", None)
        for field in ("question", "answer"):
            if field in row.meta:
                source[field] = row.meta[field]
        source["content_revision"] = row.revision
        if not source.get("unit_kind"):
            row.vector = source.get("vector")
        projection.append(action)

    if kind == "replace":
        document.chunk_num = payload["count"]
    elif delta:
        document.chunk_num = max(0, (document.chunk_num or 0) + delta)
    document.chunks_initialized = True
    operation.payload = {
        "knowledge_id": str(kb_id),
        "targets": targets,
        "clear_legacy": kind == "replace",
        "refresh": payload.get("refresh", True),
        "actions": projection,
        "ids": list(incoming),
        "source_task_id": payload.get("source_task_id"),
    }
    operation.status = "indexing"
    operation.updated_at = now
