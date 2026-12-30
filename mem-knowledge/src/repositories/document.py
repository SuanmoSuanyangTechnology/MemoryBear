"""Document repository migrated from the legacy API service."""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from typing import Any

from sqlalchemy import Select, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Session, lazyload, load_only

from ..api.query_validation import execute_list_page
from ..api.schemas.document import DocumentCreate
from ..models.owned import Document, DocumentParserConfig, Knowledge, KnowledgeType, PermissionType
from ..parser_configuration import DocumentConfiguration
from ..utils.datetime_utils import utcnow_naive
from ..utils.progress import progress_line
from .parser_configuration import AsyncParserConfigurationRepository

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DocumentBatchScope:
    kb_id: uuid.UUID
    workspace_id: uuid.UUID
    initialized_ids: frozenset[uuid.UUID] = frozenset()

    def library_query(self, *, for_write: bool = False) -> Select[tuple[uuid.UUID]]:
        query = select(Knowledge.id).where(
            Knowledge.id == self.kb_id,
            Knowledge.workspace_id == self.workspace_id,
            Knowledge.status != 2,
            Knowledge.permission_id == PermissionType.Private,
            Knowledge.type.in_((
                KnowledgeType.General, KnowledgeType.Web, KnowledgeType.ThirdParty,
            )),
        )
        # 文档统计触发器会更新库行。批量写入先取同级行锁，再跳过被占用的文档。
        return query.with_for_update(key_share=True) if for_write else query

    def lock_rechunk_document(
        self, db: Session, document_id: uuid.UUID,
    ) -> tuple[Document, str | None] | None:
        config = DocumentParserConfig.__table__.c
        if db.scalar(self.library_query(for_write=True)) is None:
            return None
        columns: tuple[Any, ...] = (
            Document.file_id, Document.chunks_delete_requested_at, Document.active_batch_id,
            Document.last_completed_batch_id, Document.run, Document.progress,
            Document.pending_handoffs,
        )
        return db.execute(
            select(Document, config.doc_type)
            .options(lazyload("*"), load_only(*columns))
            .join(DocumentParserConfig, config.document_id == Document.id)
            .where(Document.kb_id == self.kb_id, Document.id == document_id)
            .with_for_update(of=Document, key_share=True, skip_locked=True)
        ).tuples().one_or_none()


def _pending_progress_msg() -> str:
    return progress_line("等待处理")


async def get_documents_paginated_async(
    db: AsyncSession,
    filters: list,
    page: int,
    pagesize: int,
    orderby: str | None = None,
    desc: bool = False,
) -> tuple[int, list[Document]]:
    stmt = select(Document).where(Document.chunks_delete_requested_at.is_(None))
    for filter_cond in filters:
        stmt = stmt.where(filter_cond)
    total_result = await db.execute(select(func.count()).select_from(stmt.subquery()))
    total = total_result.scalar_one()
    result = await execute_list_page(
        db, stmt.offset((page - 1) * pagesize).limit(pagesize), Document,
        orderby=orderby, desc=desc,
    )
    return total, list(result.scalars().all())


async def create_document_async(db: AsyncSession, document: DocumentCreate) -> Document:
    try:
        db_document = await add_document_async(db, document)
        await db.commit()
        await db.refresh(db_document)
        return db_document
    except Exception:
        await db.rollback()
        logger.exception("Failed to create document: file_name=%s", document.file_name)
        raise


async def add_document_async(
    db: AsyncSession,
    document: DocumentCreate,
    *,
    configuration: DocumentConfiguration | None = None,
    chunk_policy_pending: bool = False,
    defer_qa: bool = False,
) -> Document:
    """Add a document row without taking ownership of the transaction."""

    values = document.model_dump()
    data = values.pop("parser_config")
    db_document = Document(
        **values, chunks_initialized=True, chunk_policy_pending=chunk_policy_pending,
    )
    repository = AsyncParserConfigurationRepository(db)
    if configuration is None:
        await repository.write_legacy_document(document.kb_id, db_document, data)
    else:
        await repository.write_document(
            document.kb_id, db_document, lambda _: configuration, defer_qa=defer_qa,
        )
    return db_document


async def get_document_by_id_async(
    db: AsyncSession,
    document_id: uuid.UUID,
) -> Document | None:
    result = await db.execute(select(Document).where(Document.id == document_id))
    return result.scalars().first()


async def get_document_by_id_in_workspace_async(
    db: AsyncSession,
    document_id: uuid.UUID,
    workspace_id: uuid.UUID,
    kb_id: uuid.UUID | None = None,
    *, include_deleting: bool = False,
) -> Document | None:
    stmt = (
        select(Document)
        .join(Knowledge, Document.kb_id == Knowledge.id)
        .where(
            Document.id == document_id,
            Knowledge.workspace_id == workspace_id,
        )
    )
    if not include_deleting:
        stmt = stmt.where(Document.chunks_delete_requested_at.is_(None))
    if kb_id is not None:
        stmt = stmt.where(Document.kb_id == kb_id)
    result = await db.execute(stmt)
    return result.scalars().first()


async def reset_documents_progress_by_kb_id_async(
    db: AsyncSession,
    kb_id: uuid.UUID,
) -> int:
    try:
        count = await stage_reset_documents_progress_by_kb_id_async(db, kb_id)
        await db.commit()
        return count
    except Exception:
        await db.rollback()
        logger.exception("Failed to reset document progress: kb_id=%s", kb_id)
        raise


async def stage_reset_documents_progress_by_kb_id_async(
    db: AsyncSession,
    kb_id: uuid.UUID,
) -> int:
    """Reset document progress without taking ownership of the transaction."""

    result = await db.execute(
        update(Document)
        .where(Document.kb_id == kb_id)
        .values(
            {
                Document.chunk_num: 0,
                Document.progress: 0,
                Document.progress_msg: _pending_progress_msg(),
                Document.process_duration: 0,
                Document.run: 0,
                Document.updated_at: utcnow_naive(),
            }
        )
        .execution_options(synchronize_session=False)
    )
    return result.rowcount or 0


async def delete_document_by_id_async(
    db: AsyncSession,
    document_id: uuid.UUID,
) -> int:
    try:
        result = await db.execute(delete(Document).where(Document.id == document_id))
        await db.commit()
        return result.rowcount or 0
    except Exception:
        await db.rollback()
        logger.exception("Failed to delete document: document_id=%s", document_id)
        raise
