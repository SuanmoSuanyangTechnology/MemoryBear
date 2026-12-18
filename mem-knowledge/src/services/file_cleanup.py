"""独立文件删除。文件登记与待删除对象键原子交接，持有数据库锁时不访问存储。"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta

from sqlalchemy import delete, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..application.runtime import ProcessRuntime
from ..errors import KnowledgeError
from ..models.owned import FILE_ROLE_SOURCE, Document, File, FileCleanup, Knowledge
from ..repositories.chunks import database_now
from ..repositories.knowledge import get_knowledge_by_id_in_workspace_async
from .knowledge_file_storage import KnowledgeFileStorage

logger = logging.getLogger(__name__)
LEASE_SECONDS = 300


async def lock_library(db: AsyncSession, kb_id: uuid.UUID, workspace_id: uuid.UUID) -> Knowledge:
    kb = await get_knowledge_by_id_in_workspace_async(db, kb_id, workspace_id, for_update=True)
    if kb is None:
        raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND")
    return kb


def _available():
    return or_(
        FileCleanup.lease_expires_at.is_(None), FileCleanup.lease_expires_at <= database_now()
    )


async def _detach(db: AsyncSession, root: uuid.UUID, kb_id: uuid.UUID) -> tuple[str, ...]:
    # 沿用单层目录删除语义。锁后重新枚举，遇到更深目录内容时整次拒绝。
    files = list(await db.scalars(
        select(File).where(
            File.kb_id == kb_id, or_(File.id == root, File.parent_id == root)
        ).order_by(File.id).with_for_update().execution_options(populate_existing=True)
    ))
    target = next((item for item in files if item.id == root), None)
    if target is None:
        raise KnowledgeError.from_code("KB_FILE_NOT_FOUND")
    ids = {item.id for item in files}
    if any(item.file_role != FILE_ROLE_SOURCE for item in files):
        raise KnowledgeError.from_code("KB_FILE_IN_USE")
    if len(ids) > 1 and (target.file_ext != "folder" or await db.scalar(
        select(File.id).where(File.kb_id == kb_id, File.parent_id.in_(ids - {root})).limit(1)
    )):
        raise KnowledgeError.from_code("KB_FILE_IN_USE")
    # 包括停用、失败、处理中和已请求删除但尚未清理完的文档。
    if await db.scalar(select(Document.id).where(Document.file_id.in_(ids)).limit(1)):
        raise KnowledgeError.from_code("KB_FILE_IN_USE")
    keys = {item.file_key for item in files if item.file_key}
    if keys and await db.scalar(
        select(File.id).where(File.file_key.in_(keys), File.id.not_in(ids)).limit(1)
    ):
        raise KnowledgeError.from_code("KB_FILE_IN_USE")
    await db.execute(delete(File).where(File.kb_id == kb_id, File.id.in_(ids)))
    return tuple(sorted(keys))


async def request_file_deletion(
    db: AsyncSession, file_id: uuid.UUID, workspace_id: uuid.UUID
) -> bool:
    """调用方持有短事务。重复请求可继续本人工作空间内的未完成任务。"""
    kb_id = await db.scalar(
        select(File.kb_id).join(Knowledge, File.kb_id == Knowledge.id)
        .where(File.id == file_id, Knowledge.workspace_id == workspace_id)
    )
    if kb_id is None:
        pending = await db.scalar(
            select(FileCleanup.file_id).join(Knowledge, Knowledge.id == FileCleanup.knowledge_id)
            .where(FileCleanup.file_id == file_id, Knowledge.workspace_id == workspace_id)
        )
        if pending is None:
            raise KnowledgeError.from_code("KB_FILE_NOT_FOUND")
        return True
    await lock_library(db, kb_id, workspace_id)
    return await enqueue_locked(db, file_id, kb_id)


async def enqueue_locked(db: AsyncSession, file_id: uuid.UUID, kb_id: uuid.UUID) -> bool:
    """调用方已锁定知识库。文件行移除与存储任务必须在同一事务提交。"""
    keys = await _detach(db, file_id, kb_id)
    if keys:
        # 为当前请求预留首次执行时间，若提交后进程退出，后台自动接管。
        now = await db.scalar(select(database_now()))
        db.add(FileCleanup(
            file_id=file_id, knowledge_id=kb_id, storage_keys=list(keys),
            next_at=now + timedelta(seconds=30),
        ))
    return bool(keys)


async def finish_file_deletion(
    runtime: ProcessRuntime, storage: KnowledgeFileStorage, file_id: uuid.UUID,
) -> None:
    token = uuid.uuid4()
    async with runtime.database.async_session() as db, db.begin():
        job = await db.get(FileCleanup, file_id, with_for_update=True)
        if job is None:
            return
        now = await db.scalar(select(database_now()))
        if job.lease_expires_at is not None and job.lease_expires_at > now:
            raise KnowledgeError.from_code("KB_CONFLICT")
        job.lease_token = token
        job.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
        keys, attempts = tuple(job.storage_keys), job.attempts

    owned = (FileCleanup.file_id == file_id, FileCleanup.lease_token == token)
    try:
        # 对象键由不可复用的文件 ID 生成。超时后可以安全重试已经不存在的对象。
        for key in keys:
            removed = await storage.delete(key)
            if removed is False and await storage.exists(key):
                raise RuntimeError("Storage did not remove the file")
    except Exception as exc:
        async with runtime.database.async_session() as db, db.begin():
            await db.execute(update(FileCleanup).where(*owned).values(
                attempts=attempts + 1, error_type=type(exc).__name__[:128],
                next_at=database_now() + timedelta(seconds=min(3600, 2 ** min(12, attempts + 1))),
                lease_token=None, lease_expires_at=None,
            ))
        logger.warning("文件清理待重试 file_id=%s error_type=%s", file_id, type(exc).__name__)
        raise KnowledgeError.from_code("KB_STORAGE_UNAVAILABLE", http_status_override=503) from exc
    async with runtime.database.async_session() as db, db.begin():
        result = await db.execute(delete(FileCleanup).where(*owned))
        if not result.rowcount:
            raise KnowledgeError.from_code("KB_CONFLICT")


def resume_file_deletions(runtime: ProcessRuntime) -> None:
    with runtime.database.sync_session() as db:
        pending = list(db.scalars(
            select(FileCleanup.file_id).where(
                _available(),
                or_(FileCleanup.next_at.is_(None), FileCleanup.next_at <= database_now()),
            ).order_by(FileCleanup.updated_at, FileCleanup.file_id).limit(10)
        ))
    for file_id in pending:
        try:
            runtime.run_async(lambda key=file_id: finish_file_deletion(
                runtime, KnowledgeFileStorage(runtime.storage), key
            ))
        except KnowledgeError as exc:
            logger.warning("后台清理文件未完成 file_id=%s code=%s", file_id, exc.code)
