"""Document repository migrated from the legacy API service."""

from __future__ import annotations

import logging
import uuid

from redbear_model.binding_writes import check_model_write
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..api.query_validation import execute_list_page
from ..api.schemas.document import DocumentCreate
from ..models.owned import Document, Knowledge
from ..parser_configuration import DocumentConfiguration
from ..utils.datetime_utils import utcnow_naive
from ..utils.progress import progress_line
from .parser_configuration import AsyncParserConfigurationRepository

logger = logging.getLogger(__name__)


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
) -> Document:
    """Add a document row without taking ownership of the transaction."""

    values = document.model_dump()
    data = values.pop("parser_config")
    db_document = Document(**values, chunks_initialized=True)
    repository = AsyncParserConfigurationRepository(db)
    if configuration is None:
        await repository.write_legacy_document(document.kb_id, db_document, data)
    else:
        await repository.write_document(document.kb_id, db_document, lambda _: configuration)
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


async def has_documents_by_kb_id_async(db: AsyncSession, kb_id: uuid.UUID) -> bool:
    documents = select(Document.id).where(Document.kb_id == kb_id)
    return bool(await db.scalar(select(documents.exists())))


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
        await db.run_sync(check_model_write, "documents", [document_id], deleting=True)
        result = await db.execute(delete(Document).where(Document.id == document_id))
        await db.commit()
        return result.rowcount or 0
    except Exception:
        await db.rollback()
        logger.exception("Failed to delete document: document_id=%s", document_id)
        raise
