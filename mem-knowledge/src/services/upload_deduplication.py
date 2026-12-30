"""Prevent concurrent duplicate uploads without holding a database session during storage IO."""

import asyncio
import logging
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager, suppress

from redis.exceptions import RedisError
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..api.dependencies import Principal
from ..application.runtime import ProcessRuntime
from ..errors import KnowledgeError
from ..models.owned import FILE_ROLE_SOURCE, Document, File, UploadFingerprint
from . import file as file_service
from .knowledge_file_storage import KnowledgeFileStorage

logger = logging.getLogger(__name__)
LEASE_TTL_SECONDS = 120
LEASE_RENEW_SECONDS = 30
LEASE_WAIT_SECONDS = 10


class DuplicateUploadError(Exception):
    def __init__(self, existing_file_name: str) -> None:
        super().__init__("KB_FILE_DUPLICATE")
        self.existing_file_name = existing_file_name


async def require_new_content(db: AsyncSession, plan: file_service.UploadPlan) -> None:
    # 删除已提交但文件清理尚未完成时，只有全部引用都在删除的原件可忽略。
    # 独立文件和仍有任一存续引用的共享原件继续占用指纹。
    references = select(Document.id).where(Document.file_id == File.id)
    live = references.where(Document.chunks_delete_requested_at.is_(None))
    filename = await db.scalar(
        select(File.file_name)
        .join(UploadFingerprint, UploadFingerprint.file_id == File.id)
        .where(
            UploadFingerprint.kb_id == plan.kb_id,
            UploadFingerprint.digest == plan.digest,
            File.kb_id == plan.kb_id,
            File.file_role == FILE_ROLE_SOURCE,
            ~references.exists() | live.exists(),
        )
        .order_by(File.created_at, File.id)
        .limit(1)
    )
    if filename is not None:
        raise DuplicateUploadError(filename)


@asynccontextmanager
async def upload_lease(
    runtime: ProcessRuntime,
    plan: file_service.UploadPlan,
) -> AsyncIterator[Callable[[], Awaitable[None]]]:
    redis = await runtime.redis.client()
    key = f"kb:upload:{runtime.settings.db_name}:{plan.kb_id}:{plan.digest}"
    lock = redis.lock(
        key, timeout=LEASE_TTL_SECONDS, blocking_timeout=LEASE_WAIT_SECONDS, thread_local=False,
    )
    try:
        acquired = await lock.acquire()
    except RedisError as exc:
        raise KnowledgeError.from_code("KB_HTTP_UNAVAILABLE") from exc
    if not acquired:
        raise KnowledgeError.from_code("KB_HTTP_UNAVAILABLE", "Upload lease wait timed out")

    lost = False

    async def renew() -> None:
        nonlocal lost
        while True:
            await asyncio.sleep(LEASE_RENEW_SECONDS)
            try:
                if await lock.extend(LEASE_TTL_SECONDS, replace_ttl=True):
                    continue
            except RedisError:
                logger.exception(
                    "续期上传判重租约失败 kb_id=%s file_id=%s", plan.kb_id, plan.file_id,
                )
            else:
                logger.warning(
                    "上传判重租约已丢失 kb_id=%s file_id=%s", plan.kb_id, plan.file_id,
                )
            lost = True
            return

    async def ensure_owned() -> None:
        try:
            if not lost and await lock.owned():
                return
        except RedisError as exc:
            raise KnowledgeError.from_code("KB_HTTP_UNAVAILABLE") from exc
        raise KnowledgeError.from_code("KB_HTTP_UNAVAILABLE", "Upload lease lost")

    renewal = asyncio.create_task(renew())
    try:
        yield ensure_owned
    finally:
        renewal.cancel()
        with suppress(asyncio.CancelledError):
            await renewal
        try:
            await lock.release()
        except RedisError:
            logger.exception("释放上传判重租约失败 kb_id=%s file_id=%s", plan.kb_id, plan.file_id)


async def save_new_upload(
    runtime: ProcessRuntime,
    storage: KnowledgeFileStorage,
    plan: file_service.UploadPlan,
    principal: Principal,
    content: bytes,
    content_type: str | None,
) -> file_service.UploadOutcome:
    return (await save_new_upload_result(
        runtime, storage, plan, principal, content, content_type
    )).unwrap()


async def save_new_upload_result(
    runtime: ProcessRuntime,
    storage: KnowledgeFileStorage,
    plan: file_service.UploadPlan,
    principal: Principal,
    content: bytes,
    content_type: str | None,
) -> file_service.UploadSaveResult:
    """Expose save facts while retaining the existing lease and cleanup timing."""
    result = file_service.UploadSaveResult(plan.file_id, plan.file_key)
    try:
        async with upload_lease(runtime, plan) as ensure_owned:
            async with runtime.database.async_session() as db:
                await require_new_content(db, plan)
            await storage.upload(plan.file_key, content, content_type)
            result.object_saved = True
            try:
                await ensure_owned()
                async with runtime.database.async_session() as db:
                    await file_service.persist_uploaded_content(
                        db, plan, principal, runtime=runtime,
                        commit=False, save_result=result,
                    )
                    # Once COMMIT starts, a connection error does not prove rollback.
                    result.commit_started = True
                    await db.commit()
                    result.committed = True
            except Exception as exc:
                if not result.commit_started:
                    await file_service.compensate_storage_upload(storage, plan.file_key)
                else:
                    logger.warning(
                        "上传事务提交结果需核对 kb_id=%s file_id=%s error_type=%s",
                        plan.kb_id, plan.file_id, type(exc).__name__,
                    )
                raise
    except Exception as exc:
        result.error = exc
    return result


async def discard_unpublished_qa_upload(
    runtime: ProcessRuntime,
    storage: KnowledgeFileStorage,
    plan: file_service.UploadPlan,
    outcome: file_service.UploadOutcome,
) -> None:
    try:
        async with runtime.database.async_session() as db:
            # 和复用原件的创建路径保持文件在前。等待 DELETE 期间可能有新引用提交，
            # 因此在删除生效后以新语句复核；若出现引用，仅回滚原件与指纹的删除。
            refs = select(Document.id).where(
                Document.file_id == outcome.file_id, Document.id != outcome.document_id,
            ).exists()
            async with db.begin_nested() as savepoint:
                deleted = await db.scalar(
                    delete(File).where(
                        File.id == outcome.file_id,
                        File.kb_id == plan.kb_id,
                        File.file_key == plan.file_key,
                        ~refs,
                    ).returning(File.id)
                )
                if deleted is not None and await db.scalar(select(refs)):
                    await savepoint.rollback()
                    deleted = None
            removed = await db.scalar(
                delete(Document).where(
                    Document.kb_id == plan.kb_id, Document.id == outcome.document_id,
                    Document.file_id == outcome.file_id,
                    # 已被重新派发、开始处理或交给删除任务的记录不再归本次补偿。
                    Document.active_batch_id.is_(None),
                    Document.last_completed_batch_id.is_(None),
                    Document.chunks_delete_requested_at.is_(None),
                    Document.run == 0,
                    Document.progress <= 0,
                ).returning(Document.id)
            )
            if removed is None:
                await db.rollback()
                return
            await db.commit()
    except Exception:
        logger.exception(
            "清理未派发问答上传失败 kb_id=%s document_id=%s file_id=%s",
            plan.kb_id, outcome.document_id, outcome.file_id,
        )
        return
    if deleted is not None:
        await file_service.compensate_storage_upload(storage, plan.file_key)
