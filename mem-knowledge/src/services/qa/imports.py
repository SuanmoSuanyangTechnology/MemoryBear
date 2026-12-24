"""预览只登记临时文件。确认通过条件更新认领预览，重复请求返回相同任务。"""

import asyncio
import json
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from ...api.schemas.qa_entries import checked_text
from ...errors import KnowledgeError
from ...models.owned import QAEntry, QAJob, QASettings
from ...repositories import qa
from ...utils.datetime_utils import to_timestamp_ms, utcnow_naive
from ..knowledge_file_storage import KnowledgeFileStorage
from .files import parse_file

PREVIEW_SECONDS = 1800
ACTIVE = ("pending", "running")


def _encode(rows):
    return json.dumps(rows, ensure_ascii=False).encode("utf-8")


async def preview(runtime, kb_id, principal, mode, filename, data):
    async with runtime.database.async_session() as db:
        lib = await qa.library(db, kb_id, principal, write=True)
        current_count = await db.scalar(select(func.count(QAEntry.id)).where(lib.active))
    try:
        filename = checked_text(filename.replace("\\", "/").rsplit("/", 1)[-1])
    except ValueError as exc:
        raise KnowledgeError.from_code("KB_VALIDATION_ERROR", status_code=422) from exc
    rows, invalid, errors = await asyncio.to_thread(parse_file, filename, data)
    result = dict(
        preview_id=None,
        mode=mode,
        base_version=lib.version,
        current_count=current_count,
        expires_at=None,
        can_import=not invalid,
        total=len(rows) + invalid,
        valid_count=len(rows),
        invalid_count=invalid,
        errors=errors,
    )
    if invalid:
        return result
    identity = uuid4()
    key = f"kb/{kb_id}/qa-preview/{identity}.json"
    expires = utcnow_naive() + timedelta(seconds=PREVIEW_SECONDS)
    # 先登记过期清理，存储写入结果不确定或客户端中断也不会遗留无人认领的文件。
    async with runtime.database.async_session() as db, db.begin():
        db.add(
            QAJob(
                id=identity,
                kb_id=kb_id,
                kind="preview",
                actor_id=principal.actor_id,
                next_at=expires,
                args={
                    "key": key,
                    "source": filename,
                    "base_version": lib.version,
                    "mode": mode,
                    "total": len(rows),
                    "dataset": str(lib.dataset_id),
                    "generation": str(lib.generation),
                    "embedding_id": str(lib.embedding_id),
                },
            )
        )
    storage = KnowledgeFileStorage(runtime.storage)
    try:
        await storage.upload(key, await asyncio.to_thread(_encode, rows), "application/json")
    except Exception as exc:
        raise KnowledgeError.from_code("KB_HTTP_UNAVAILABLE") from exc
    result.update(preview_id=identity, expires_at=to_timestamp_ms(expires))
    return result


def initial(total):
    return dict(
        stage="queued",
        total=total,
        processed=0,
        success_count=0,
        skipped_count=0,
        conflict_count=0,
        failed_count=0,
        errors=[],
        message="等待处理",
    )


async def _replay(db, kb_id, actor_id, body):
    job = await db.scalar(
        select(QAJob)
        .where(
            QAJob.kb_id == kb_id,
            QAJob.actor_id == actor_id,
            QAJob.request_key == body.idempotency_key,
        )
        .execution_options(populate_existing=True)
    )
    if job is None:
        return None
    if (
        job.id != body.preview_id
        or job.args["mode"] != body.mode
        or job.args["base_version"] != body.base_version
    ):
        raise qa.conflict("请求键已用于其他导入")
    return {"task_id": job.id, "status": "pending"}


async def submit(db, kb_id, principal, body):
    lib = await qa.library(db, kb_id, principal, write=True)
    actor = principal.actor_id
    if result := await _replay(db, kb_id, actor, body):
        return result
    job = await db.scalar(
        select(QAJob).where(
            QAJob.id == body.preview_id,
            QAJob.kb_id == kb_id,
            QAJob.actor_id == actor,
            QAJob.kind.in_(("preview", "import")),
        )
    )
    if job is None:
        raise qa.conflict("预览无效或已过期，请重新上传")
    if job.args["mode"] != body.mode or job.args["base_version"] != body.base_version:
        raise qa.conflict("预览参数不一致，请重新预览")
    current = utcnow_naive()
    try:
        accepted = await db.scalar(
            update(QAJob)
            .where(
                QAJob.id == job.id,
                QAJob.kind == "preview",
                QAJob.next_at > current,
                select(QASettings.kb_id)
                .where(
                    QASettings.kb_id == kb_id,
                    QASettings.version == body.base_version,
                    QASettings.dataset_id == lib.dataset_id,
                )
                .exists(),
            )
            .values(
                kind="import",
                request_key=body.idempotency_key,
                next_at=current,
                progress=initial(job.args["total"]),
            )
            .returning(QAJob.id)
            .execution_options(synchronize_session=False)
        )
        if accepted is not None:
            await db.commit()
            return {"task_id": accepted, "status": "pending"}
    except IntegrityError as exc:
        await db.rollback()
        if getattr(exc.orig, "sqlstate", None) != "23505":
            raise
        if result := await _replay(db, kb_id, actor, body):
            return result
        raise qa.conflict("当前库已有导入任务，请查询进度") from exc
    if result := await _replay(db, kb_id, actor, body):
        return result
    raise qa.conflict("预览过期、已确认或库内容变化，请刷新后重试")


async def status(db, kb_id, principal, task_id=None):
    await qa.library(db, kb_id, principal, write=True)
    stmt = select(QAJob).where(QAJob.kb_id == kb_id, QAJob.kind == "import")
    if task_id is None:
        job = await db.scalar(stmt.where(QAJob.status.in_(ACTIVE)))
        return {"task_id": job.id if job else None}
    job = await db.scalar(stmt.where(QAJob.id == task_id))
    if not job:
        raise qa.missing()
    return {"task_id": job.id, "mode": job.args["mode"], "status": job.status, **job.progress}
