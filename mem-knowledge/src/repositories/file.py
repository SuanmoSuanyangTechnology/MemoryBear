"""File repository migrated to the service async database boundary."""

from __future__ import annotations

import logging
import uuid

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased

from ..api.query_validation import execute_list_page
from ..api.schemas.file import FileCreate
from ..models.owned import FILE_ROLE_SOURCE, Document, File, Knowledge

logger = logging.getLogger(__name__)


async def get_document_folder(
    db: AsyncSession, kb_id: uuid.UUID, file_id: uuid.UUID,
) -> dict[str, str | None] | None:
    """在同知识库范围内取原文件所在目录。"""
    row_folder = aliased(File)
    row = (
        await db.execute(
            select(File.parent_id, row_folder.file_name)
            .outerjoin(
                row_folder,
                and_(
                    row_folder.id == File.parent_id, row_folder.kb_id == kb_id,
                    row_folder.file_ext == "folder",
                ),
            )
            .where(File.id == file_id, File.kb_id == kb_id)
        )
    ).one_or_none()
    if row is None:
        return None
    if row.parent_id is None or row.parent_id == kb_id:
        return {"id": str(kb_id), "name": None}
    return {"id": str(row.parent_id), "name": row.file_name} if row.file_name else None


def visible_file():
    """原件、派生图片和直链共用删除屏障。"""
    deleting = select(Document.id).where(
        Document.chunks_delete_requested_at.is_not(None),
        or_(Document.file_id == File.id, Document.id == File.source_document_id),
    ).correlate(File).exists()
    shared = select(Document.id).where(
        Document.file_id == File.id,
        Document.kb_id == File.kb_id,
        Document.chunks_delete_requested_at.is_(None),
    ).correlate(File).exists()
    return or_(~deleting, and_(File.file_role == FILE_ROLE_SOURCE, shared))


def bindable_file(kb_id: uuid.UUID, file_id: uuid.UUID):
    """创建文档与清理原件共用文件行锁，删除中的原件不再接受新引用。"""
    deleting = select(Document.id).where(
        Document.file_id == File.id, Document.chunks_delete_requested_at.is_not(None)
    ).correlate(File).exists()
    return select(File).where(
        File.id == file_id,
        File.kb_id == kb_id,
        File.file_role == FILE_ROLE_SOURCE,
        File.file_ext != "folder",
        ~deleting,
    ).with_for_update().execution_options(populate_existing=True)


async def get_files_paginated_async(
    db: AsyncSession,
    filters: list,
    page: int,
    pagesize: int,
    orderby: str | None = None,
    desc: bool = False,
) -> tuple[int, list[File]]:
    stmt = select(File).where(visible_file())
    for filter_cond in filters:
        stmt = stmt.where(filter_cond)
    total_result = await db.execute(select(func.count()).select_from(stmt.subquery()))
    total = total_result.scalar_one()
    result = await execute_list_page(
        db, stmt.offset((page - 1) * pagesize).limit(pagesize), File,
        orderby=orderby, desc=desc,
    )
    return total, list(result.scalars().all())


async def create_file_async(db: AsyncSession, file: FileCreate) -> File:
    try:
        db_file = await add_file_async(db, file)
        await db.commit()
        await db.refresh(db_file)
        return db_file
    except Exception:
        await db.rollback()
        logger.exception("Failed to create file: file_name=%s", file.file_name)
        raise


async def add_file_async(
    db: AsyncSession,
    file: FileCreate,
    *,
    file_id: uuid.UUID | None = None,
) -> File:
    """Add a file row without taking ownership of the transaction."""

    values = file.model_dump()
    if file_id is not None:
        values["id"] = file_id
    db_file = File(**values)
    db.add(db_file)
    await db.flush()
    return db_file


async def get_file_by_id_async(db: AsyncSession, file_id: uuid.UUID) -> File | None:
    result = await db.execute(select(File).where(File.id == file_id, visible_file()))
    return result.scalars().first()


async def get_file_by_id_in_workspace_async(
    db: AsyncSession,
    file_id: uuid.UUID,
    workspace_id: uuid.UUID,
    kb_id: uuid.UUID | None = None,
) -> File | None:
    stmt = (
        select(File)
        .join(Knowledge, File.kb_id == Knowledge.id)
        .where(
            File.id == file_id,
            visible_file(),
            Knowledge.workspace_id == workspace_id,
        )
    )
    if kb_id is not None:
        stmt = stmt.where(File.kb_id == kb_id)
    result = await db.execute(stmt)
    return result.scalars().first()


async def get_files_by_parent_id_async(
    db: AsyncSession,
    parent_id: uuid.UUID | None,
) -> list[File]:
    stmt = select(File).where(visible_file())
    if parent_id:
        stmt = stmt.where(File.parent_id == parent_id)
    result = await db.execute(stmt)
    return list(result.scalars().all())


async def delete_file_by_id_async(db: AsyncSession, file_id: uuid.UUID) -> int:
    try:
        result = await db.execute(delete(File).where(File.id == file_id))
        await db.commit()
        return result.rowcount or 0
    except Exception:
        await db.rollback()
        logger.exception("Failed to delete file: file_id=%s", file_id)
        raise


async def delete_files_by_ids_async(
    db: AsyncSession,
    file_ids: tuple[uuid.UUID, ...],
) -> int:
    """Delete exactly the supplied file rows without committing."""

    if not file_ids:
        return 0
    result = await db.execute(delete(File).where(File.id.in_(file_ids)))
    return result.rowcount or 0
