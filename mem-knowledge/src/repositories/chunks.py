"""分块的固定字段、文档锁和索引进度。"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import and_, func, or_, select, update
from sqlalchemy.orm import Session, lazyload

from ..errors import KnowledgeError
from ..models.owned import Chunk, Document
from ..rag.models.chunk import DocumentChunk
from ..utils.datetime_utils import to_timestamp_ms, utcnow_naive

PARENT_CHILD_TYPES = frozenset({"parent", "child"})
REFERENCE_ONLY = frozenset({"parent", "source"})
CHUNK_TYPES = frozenset({"chunk", "parent", "child", "source", "qa"})
BLOCK_TYPES = frozenset({"text", "table", "list", "image", "code"})
CHUNK_ORDER = (Chunk.sort_id, Chunk.chunk_id)


class InvalidChunk(ValueError):
    def __init__(self, field: str):
        super().__init__(field)
        self.field = field


class BatchSuperseded(RuntimeError):
    """当前任务已被取消或被新批次替代。"""


def checked_text(value: Any, field: str, *, limit: int | None = None) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or "\x00" in value or (limit and len(value) > limit):
        raise InvalidChunk(field)
    return value


def integer_field(value: Any, field: str) -> int:
    if not isinstance(value, (int, str)) or isinstance(value, bool):
        raise InvalidChunk(field)
    try:
        result = int(value)
    except ValueError as exc:
        raise InvalidChunk(field) from exc
    if not -(2**63) <= result < 2**63:
        raise InvalidChunk(field)
    return result


@dataclass(frozen=True)
class ChunkData:
    chunk_id: str
    sort_id: int
    content: str
    status: int
    is_enabled: bool
    chunk_type: str | None
    block_type: str | None
    parent_id: str | None
    source_chunk_id: str | None
    question: str | None
    answer: str | None
    asset_file_ids: tuple[str, ...]
    vision_text: str | None
    heading: str | None

    @classmethod
    def from_document_chunk(cls, chunk: DocumentChunk) -> ChunkData:
        meta = chunk.metadata
        chunk_id = checked_text(meta.get("doc_id"), "chunk_id", limit=256)
        if not chunk_id:
            raise InvalidChunk("chunk_id")
        if not isinstance(chunk.page_content, str):
            raise InvalidChunk("content")
        chunk_type = checked_text(meta.get("chunk_type"), "chunk_type")
        if chunk_type is not None and chunk_type not in CHUNK_TYPES:
            raise InvalidChunk("chunk_type")
        block_type = checked_text(meta.get("block_type"), "block_type")
        if block_type is not None and block_type not in BLOCK_TYPES:
            raise InvalidChunk("block_type")
        status = integer_field(meta.get("status", 1), "status")
        if status not in {0, 1}:
            raise InvalidChunk("status")
        enabled = meta.get("is_enabled", True)
        if not isinstance(enabled, bool):
            raise InvalidChunk("is_enabled")
        raw_assets = meta.get("asset_file_ids")
        if raw_assets is None:
            raw_assets = []
        if not isinstance(raw_assets, (list, tuple)):
            raise InvalidChunk("asset_file_ids")
        # 保留正文的全部有序图片引用。向量上限由检索单元构建器处理。
        assets: dict[str, None] = {}
        for asset in raw_assets:
            asset = checked_text(asset, "asset_file_ids")
            if not asset:
                raise InvalidChunk("asset_file_ids")
            assets[asset] = None
        parent_id = checked_text(meta.get("parent_id"), "parent_id", limit=256)
        if chunk_type == "child" and not parent_id:
            raise InvalidChunk("parent_id")
        source_id = checked_text(meta.get("source_chunk_id"), "source_chunk_id", limit=256)
        return cls(
            chunk_id=chunk_id,
            sort_id=integer_field(meta.get("sort_id", 0), "sort_id"),
            content=chunk.page_content,
            status=status,
            is_enabled=enabled,
            chunk_type=chunk_type,
            block_type=block_type,
            parent_id=parent_id or None,
            source_chunk_id=source_id or None,
            question=checked_text(meta.get("question"), "question") if chunk_type == "qa" else None,
            answer=checked_text(meta.get("answer"), "answer") if chunk_type == "qa" else None,
            asset_file_ids=tuple(assets),
            vision_text=checked_text(meta.get("vision_text"), "vision_text"),
            heading=checked_text(meta.get("heading"), "heading"),
        )

    @classmethod
    def from_row(cls, row: Chunk) -> ChunkData:
        return cls(
            row.chunk_id,
            row.sort_id,
            row.content,
            row.status,
            row.is_enabled,
            row.chunk_type,
            row.block_type,
            row.parent_id,
            row.source_chunk_id,
            row.question,
            row.answer,
            tuple(row.asset_file_ids),
            row.vision_text,
            row.heading,
        )

    def as_document_chunk(self, document: Document, *, qa_list: bool = False) -> DocumentChunk:
        metadata = {
            "doc_id": self.chunk_id,
            "document_id": str(document.id),
            "knowledge_id": str(document.kb_id),
            "sort_id": self.sort_id,
            "status": self.status,
            "is_enabled": self.is_enabled,
            "file_id": str(document.file_id),
            "file_name": document.file_name,
            "file_created_at": to_timestamp_ms(document.created_at),
        }
        for key in (
            "chunk_type",
            "block_type",
            "parent_id",
            "source_chunk_id",
            "question",
            "answer",
            "vision_text",
            "heading",
        ):
            if (value := getattr(self, key)) is not None:
                metadata[key] = value
        if self.asset_file_ids:
            metadata["asset_file_ids"] = list(self.asset_file_ids)
        content = self.content
        if qa_list and self.chunk_type == "qa":
            content = f"question: {self.question or self.content}\nanswer: {self.answer or ''}"
        return DocumentChunk(page_content=content, metadata=metadata)

    @property
    def counts(self) -> bool:
        return self.chunk_type != "parent" and not (
            self.chunk_type == "qa" and self.source_chunk_id
        )

    @property
    def reference_only(self) -> bool:
        return self.chunk_type in REFERENCE_ONLY


def database_now():
    return func.timezone("UTC", func.clock_timestamp(), type_=Chunk.lease_expires_at.type)


def public_documents():
    return (
        Document.chunks_delete_requested_at.is_(None),
        Document.active_batch_id.is_(None),
        Document.run == 0,
        Document.progress == 1,
    )


def document_for_update(
    db: Session, document_id: uuid.UUID, knowledge_id: uuid.UUID | None = None
) -> Document | None:
    query = select(Document).options(lazyload("*")).where(Document.id == document_id)
    if knowledge_id is not None:
        query = query.where(Document.kb_id == knowledge_id)
    return db.scalar(query.with_for_update().execution_options(populate_existing=True))


def chunk_rows(document_id: uuid.UUID):
    return select(Chunk).where(Chunk.document_id == document_id)


def lookup_chunk(db: Session, document_id: uuid.UUID, chunk_id: str) -> Chunk | None:
    return db.get(Chunk, (document_id, chunk_id))


def require_chunk_type(document: Document, kind: str | None) -> None:
    """在文档锁内复核实际模式，防止旧请求、导入任务或历史回填写入不相容的块。"""
    if document.parent_child_mode and kind not in PARENT_CHILD_TYPES:
        raise KnowledgeError.from_code("KB_PARENT_CHILD_CHUNK_TYPE_REQUIRED")


def edit_batch_id(batch: str) -> str:
    """同一解析批次期间的接口写入单独归组，只保护到本轮收尾。"""
    return f"edit:{uuid.uuid5(uuid.NAMESPACE_OID, batch).hex}"


def check_relations(db: Session, document: Document, chunk: ChunkData) -> list[Chunk]:
    targets = []
    require_chunk_type(document, chunk.chunk_type)
    for ref, expected in ((chunk.parent_id, "parent"), (chunk.source_chunk_id, "source")):
        if ref is None:
            continue
        target = lookup_chunk(db, document.id, ref)
        if (
            target is None
            or target.deleted
            or target.knowledge_id != document.kb_id
            or target.chunk_type != expected
        ):
            raise InvalidChunk("parent_id" if expected == "parent" else "source_chunk_id")
        targets.append(target)
    return targets


def chunk_values(
    document: Document, data: ChunkData, *, batch: str | None = None, historical: bool = False,
) -> dict:
    require_chunk_type(document, data.chunk_type)
    return dict(
        document_id=document.id,
        knowledge_id=document.kb_id,
        **asdict(data),
        batch_id=batch,
        revision=0,
        index_attempts=0,
        deleted=False,
        es_issued_slots=[],
        index_status="done" if historical else "pending",
        indexed_revision=0 if historical else None,
        counted_in_document=historical and data.counts,
        updated_at=utcnow_naive(),
    )


def insert_chunk(
    db: Session,
    document: Document,
    data: ChunkData,
    *,
    batch: str | None = None,
    historical: bool = False,
) -> Chunk:
    row = Chunk(**chunk_values(document, data, batch=batch, historical=historical))
    db.add(row)
    return row


def revise(row: Chunk, *, needs_es: bool) -> None:
    row.revision += 1
    row.index_attempts = 0
    row.next_index_at = None
    row.lease_token = None
    row.lease_expires_at = None
    row.index_error = None
    row.index_profile_key = None
    row.index_status = "pending" if needs_es else "not_required"
    if not needs_es:
        row.indexed_revision = None
    row.updated_at = utcnow_naive()


def change_chunk(row: Chunk, data: ChunkData) -> bool:
    if ChunkData.from_row(row) == data:
        return False
    for field, value in asdict(data).items():
        setattr(row, field, value)
    revise(row, needs_es=True)
    return True


def retry_failed(row: Chunk) -> bool:
    """显式重试只恢复本修订，保留曾发出的单元位置和配置指纹。"""
    if row.index_status != "failed":
        return False
    row.index_status = "pending"
    row.next_index_at = None
    row.index_attempts = 0
    row.index_error = None
    row.updated_at = utcnow_naive()
    return True


def retire(row: Chunk) -> bool:
    if row.deleted:
        return retry_failed(row)
    row.deleted = True
    revise(row, needs_es=True)
    return True


def settle_count(document: Document, row: Chunk) -> None:
    # 解析批次仍在完成时统一计数，避免每页索引回执都触发知识库汇总。
    if document.active_batch_id and row.batch_id == document.active_batch_id:
        return
    # 整篇替换已经接管，旧来源的迟到成功不能计入新轮次。删除和独立编辑仍正常结算。
    if (document.active_batch_mode == "replace" and not row.deleted
            and row.batch_id and row.batch_id.startswith(("parse:", "qa:"))):
        return
    desired = not row.deleted and ChunkData.from_row(row).counts
    difference = int(desired) - int(row.counted_in_document)
    if difference:
        document.chunk_num = max(0, (document.chunk_num or 0) + difference)
        row.counted_in_document = desired


def ensure_writable(document: Document | None) -> Document:
    if document is None or document.chunks_delete_requested_at is not None:
        raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
    return document


def allocate_sort_ids(db: Session, document: Document) -> int:
    return db.scalar(select(func.max(Chunk.sort_id)).where(Chunk.document_id == document.id)) or 0


def outstanding():
    return and_(
        Chunk.index_status != "not_required",
        or_(Chunk.index_status != "done", Chunk.revision.is_distinct_from(Chunk.indexed_revision)),
    )


@dataclass(frozen=True)
class Claim:
    document_id: uuid.UUID
    knowledge_id: uuid.UUID
    data: ChunkData
    revision: int
    token: uuid.UUID
    attempts: int
    deleted: bool
    recovery_only: bool
    issued: tuple[str, ...] = ()
    batch_id: str | None = None


def claim_chunks(
    db: Session, limit: int, lease_seconds: int, max_attempts: int,
    *, target: tuple[uuid.UUID, str, int] | None = None,
) -> list[Claim]:
    now = db.scalar(select(database_now()))
    due = and_(
        Chunk.index_status == "pending",
        or_(Chunk.next_index_at.is_(None), Chunk.next_index_at <= now),
    )
    expired = and_(Chunk.index_status == "indexing", Chunk.lease_expires_at <= now)
    eligible = select(Document.id).where(
        Document.id == Chunk.document_id,
        Document.kb_id == Chunk.knowledge_id,
        Document.chunks_delete_requested_at.is_(None),
    ).exists()
    stmt = select(Chunk).where(eligible, or_(due, expired))
    if target is not None:
        doc, key, revision = target
        stmt = stmt.where(
            Chunk.document_id == doc, Chunk.chunk_id == key, Chunk.revision == revision
        )
    rows = db.scalars(
        stmt
        .order_by(
            func.coalesce(Chunk.next_index_at, Chunk.lease_expires_at, Chunk.updated_at),
            Chunk.document_id,
            Chunk.chunk_id,
        )
        .limit(limit)
        .with_for_update(skip_locked=True)
    )
    return lease_chunks(rows, now, lease_seconds, max_attempts)


def lease_chunks(
    rows: Iterable[Chunk], now: datetime, lease_seconds: int, max_attempts: int,
) -> list[Claim]:
    """仅在持有待领取行或本事务新建行时调用，提交时一并公布执行权。"""
    claimed = []
    for row in rows:
        recovery = row.index_attempts >= max_attempts
        if not recovery:
            row.index_attempts += 1
        row.index_status = "indexing"
        row.lease_token = uuid.uuid4()
        row.lease_expires_at = now + timedelta(seconds=lease_seconds)
        claimed.append(
            Claim(
                row.document_id,
                row.knowledge_id,
                ChunkData.from_row(row),
                row.revision,
                row.lease_token,
                row.index_attempts,
                row.deleted,
                recovery,
                tuple(row.es_issued_slots),
                batch_id=row.batch_id,
            )
        )
    return claimed


def claim_matches(claim: Claim):
    return (
        select(Document.id).where(
            Document.id == claim.document_id, Document.kb_id == claim.knowledge_id,
            Document.chunks_delete_requested_at.is_(None),
        ).exists(),
        Chunk.document_id == claim.document_id,
        Chunk.chunk_id == claim.data.chunk_id,
        Chunk.revision == claim.revision,
        Chunk.index_status == "indexing",
        Chunk.lease_token == claim.token,
        Chunk.lease_expires_at > database_now(),
    )


def renew_lease(db: Session, claim: Claim, lease_seconds: int) -> None:
    db.execute(
        update(Chunk)
        .where(*claim_matches(claim))
        .values(lease_expires_at=database_now() + timedelta(seconds=lease_seconds))
    )


def lock_projection_source(db: Session, kb_id: uuid.UUID, doc_id: uuid.UUID) -> bool:
    # 先锁文档再登记位置。删除事务看到的集合因此包含此前已获准写出的全部物理 ID。
    return db.scalar(
        select(Document.id).where(
            Document.id == doc_id, Document.kb_id == kb_id,
            Document.chunks_delete_requested_at.is_(None)
        ).with_for_update(read=True)
    ) is not None


def reserve_slots(db: Session, claim: Claim, desired: set[str], profile: str) -> Claim | None:
    if not lock_projection_source(db, claim.knowledge_id, claim.document_id):
        return None
    row = db.scalar(select(Chunk).where(*claim_matches(claim)).with_for_update())
    if row is None or row.lease_expires_at <= db.scalar(select(database_now())):
        return None
    return record_slots(row, claim, desired, profile)


def record_slots(row: Chunk, claim: Claim, desired: set[str], profile: str) -> Claim | None:
    if row.index_profile_key is not None and row.index_profile_key != profile:
        if not claim.recovery_only:
            revise(row, needs_es=True)
        return None
    row.index_profile_key = profile
    issued = tuple(sorted(set(row.es_issued_slots) | desired))
    row.es_issued_slots = list(issued)
    return replace(claim, issued=issued)


def write_receipt(db: Session, claim: Claim, error: str | None, max_attempts: int) -> Chunk | None:
    row = db.scalar(select(Chunk).where(*claim_matches(claim)).with_for_update())
    if row is None or row.lease_expires_at <= db.scalar(select(database_now())):
        return None
    apply_receipt(row, claim, error, max_attempts, db.scalar(select(database_now())))
    db.flush()
    return row


def apply_receipt(row, claim, error, max_attempts, now):
    row.lease_token = None
    row.lease_expires_at = None
    row.next_index_at = None
    row.index_error = error
    if error is None:
        row.index_status = "done"
        row.indexed_revision = claim.revision
    elif claim.attempts >= max_attempts:
        row.index_status = "failed"
    else:
        row.index_status = "pending"
        row.next_index_at = now + timedelta(
            seconds=min(2 ** (claim.attempts - 1), 60)
        )
