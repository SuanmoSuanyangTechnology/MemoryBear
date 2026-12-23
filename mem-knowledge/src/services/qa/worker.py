"""问答任务执行。慢调用均位于事务外，回执与权限、代次及执行权一起验证。"""

import asyncio
import logging
from contextlib import suppress
from datetime import timedelta
from uuid import UUID

from sqlalchemy import delete, select, update

from ...errors import KnowledgeError
from ...errors.model_errors import ModelRole
from ...models.owned import Knowledge, QAEntry, QAJob, QASettings
from ...rag.qa import index
from ...repositories import qa
from ...repositories.qa_jobs import LEASE_SECONDS, LostLease, claim, record
from ...utils.datetime_utils import utcnow_naive
from ..knowledge_file_storage import KnowledgeFileStorage
from ..knowledge_retrieval_preparation import KnowledgeRetrievalPreparation
from . import builds

logger = logging.getLogger(__name__)
MAX_ATTEMPTS = 3


async def embedding_snapshot(db, lib):
    if not lib.embedding_id:
        raise KnowledgeError.from_code("KB_RETRIEVAL_EMBEDDING_MODEL_NOT_CONFIGURED")
    return await KnowledgeRetrievalPreparation._snapshot_model(
        db,
        lib.embedding_id,
        lib.tenant_id,
        model_role=ModelRole.EMBEDDING,
    )


def _same_entry(job):
    return (
        QAEntry.id == UUID(job.args["id"]),
        QAEntry.kb_id == job.kb_id,
        QAEntry.row_version == job.args["revision"],
        QAEntry.is_enabled.is_(True),
        QAEntry.deleted_at.is_(None),
        QAEntry.index_status.in_(("indexing", "pending")),
        select(QASettings.kb_id)
        .join(Knowledge, Knowledge.id == QASettings.kb_id)
        .where(
            QASettings.kb_id == job.kb_id,
            QASettings.generation == UUID(job.args["generation"]),
            QASettings.dataset_id == QAEntry.dataset_id,
            Knowledge.status != 2,
        )
        .exists(),
    )


async def index_one(runtime, job):
    async with runtime.database.async_session() as db, db.begin():
        lib = await qa.load_library(db, job.kb_id)
        row = await db.scalar(
            update(QAEntry)
            .where(*_same_entry(job))
            .values(index_status="indexing")
            .returning(QAEntry)
            .execution_options(synchronize_session=False)
        )
        if lib is None:
            raise qa.missing()
        if row is None:
            await record(db, job, status="succeeded")
            return "succeeded"
        model = await embedding_snapshot(db, lib)
        data = builds.projection(row)
        await record(db, job)
    await index.write(runtime, lib, model, [data])
    async with runtime.database.async_session() as db, db.begin():
        current = await db.scalar(
            update(QAEntry)
            .where(*_same_entry(job))
            .values(index_status="ready", index_error=None)
            .returning(QAEntry.id)
            .execution_options(synchronize_session=False)
        )
        revision = job.args["revision"]
        if revision > 1 or not current:
            qa.stage(
                db,
                job.kb_id,
                job.actor_id,
                "cleanup",
                {
                    "index": lib.index_name,
                    "entry_id": job.args["id"],
                    "before": revision if current else revision + 1,
                },
            )
        await record(db, job, status="succeeded")
    return "succeeded"


async def _cleanup(runtime, job):
    args = job.args
    if "key" in args:
        await KnowledgeFileStorage(runtime.storage).delete(args["key"])
    if args.get("entry_id"):
        await index.remove_before(
            await runtime.elasticsearch.client(), args["index"], args["entry_id"], args["before"]
        )
    if args.get("drop_generation"):
        generation = UUID(args["drop_generation"])
        async with runtime.database.async_session() as db:
            live = await qa.load_library(db, job.kb_id)
            if live and live.generation == generation:
                raise RuntimeError("不能清理生效中的索引")
        await index.drop_index(await runtime.elasticsearch.client(), job.kb_id, generation)
    if args.get("purge"):
        await _purge(runtime, job)
        return "succeeded"
    async with runtime.database.async_session() as db, db.begin():
        if dataset := args.get("drop_dataset"):
            await db.execute(
                delete(QAEntry).where(
                    QAEntry.kb_id == job.kb_id,
                    QAEntry.dataset_id == UUID(dataset),
                    ~select(QASettings.kb_id)
                    .where(
                        QASettings.kb_id == job.kb_id,
                        QASettings.dataset_id == UUID(dataset),
                    )
                    .exists(),
                )
            )
        await record(db, job, status="succeeded")
        await db.execute(delete(QAJob).where(QAJob.id == job.id))
    return "succeeded"


async def _purge(runtime, job):
    async with runtime.database.async_session() as db, db.begin():
        if not await db.scalar(
            select(Knowledge.id).where(Knowledge.id == job.kb_id, Knowledge.status == 2)
        ):
            raise RuntimeError("清理目标未删除")
        await record(db, job)
        keys = set(
            await db.scalars(
                select(QAJob.args["key"].astext).where(
                    QAJob.kb_id == job.kb_id,
                    QAJob.args["key"].astext.is_not(None),
                )
            )
        )
        # 已开始执行的任务先收尾，确认不会再写入 ES 后清理全部代次。
        if await db.scalar(
            select(QAJob.id)
            .where(
                QAJob.kb_id == job.kb_id,
                QAJob.id != job.id,
                QAJob.status == "running",
                QAJob.next_at > utcnow_naive(),
            )
            .limit(1)
        ):
            raise RuntimeError("等待在途问答任务结束")
        await db.execute(
            update(QAJob)
            .where(
                QAJob.kb_id == job.kb_id,
                QAJob.id != job.id,
            )
            .values(status="failed", lease_token=None, next_at=None)
        )
    for key in keys:
        await KnowledgeFileStorage(runtime.storage).delete(key)
    client = await runtime.elasticsearch.client()
    prefix = f"qa_{job.kb_id.hex}_"
    indices = await client.indices.get(index=prefix + "*", allow_no_indices=True)
    for name in indices:
        if name.startswith(prefix):
            await client.indices.delete(index=name, ignore_unavailable=True)
    async with runtime.database.async_session() as db, db.begin():
        await record(db, job, status="succeeded")
        await db.execute(delete(QASettings).where(QASettings.kb_id == job.kb_id))


async def _heartbeat(runtime, job):
    while True:
        await asyncio.sleep(LEASE_SECONDS / 3)
        try:
            async with runtime.database.async_session() as db, db.begin():
                await record(db, job)
        except LostLease:
            return
        except Exception:
            logger.exception("问答任务续期失败 job_id=%s", job.id)


async def _failure(runtime, job, exc):
    async with runtime.database.async_session() as db, db.begin():
        if job.kind == "cleanup" or (
            (not isinstance(exc, KnowledgeError) or exc.retryable) and job.attempts < MAX_ATTEMPTS
        ):
            await record(
                db,
                job,
                status="pending",
                lease_token=None,
                next_at=utcnow_naive() + timedelta(seconds=min(300, job.attempts * 5)),
            )
            return "pending"
        state = "failed"
        if job.kind == "index":
            await db.execute(
                update(QAEntry)
                .where(*_same_entry(job))
                .values(
                    index_status="failed",
                    index_error="问答索引失败，请检查嵌入模型后重试",
                )
                .execution_options(synchronize_session=False)
            )
            progress = {}
        else:
            state, progress = await builds.abandon(db, job, exc)
        await record(db, job, status=state, progress=progress)
        return state


async def execute(runtime, job_id):
    job = await claim(runtime, UUID(str(job_id)))
    if job is None:
        return "skipped"
    heartbeat = asyncio.create_task(_heartbeat(runtime, job))
    try:
        try:
            if job.kind == "cleanup":
                return await _cleanup(runtime, job)
            if job.attempts > MAX_ATTEMPTS:
                raise RuntimeError("问答任务接管次数超限")
            if job.kind == "index":
                return await index_one(runtime, job)
            return await builds.run(runtime, job, embedding_snapshot)
        except LostLease:
            return "skipped"
        except Exception as exc:
            logger.warning(
                "问答任务失败 kb_id=%s job_id=%s kind=%s attempt=%s error=%s",
                job.kb_id,
                job.id,
                job.kind,
                job.attempts,
                type(exc).__name__,
            )
            return await _failure(runtime, job, exc)
    except LostLease:
        return "skipped"
    finally:
        heartbeat.cancel()
        with suppress(asyncio.CancelledError):
            await heartbeat
