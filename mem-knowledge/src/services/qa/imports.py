"""前端提交结构化条目，服务登记一个导入任务。请求重发复用同一个任务。"""

import asyncio
import hashlib
import json
from datetime import timedelta
from uuid import uuid4

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError

from ...api.schemas.qa_entries import QAImportRequest, checked_text
from ...errors import KnowledgeError
from ...models.owned import Knowledge, QAJob, QASettings
from ...repositories import qa
from ...utils.datetime_utils import utcnow_naive
from ..knowledge_file_storage import KnowledgeFileStorage

UNCLAIMED_SECONDS = 1800


def _encode(body):
    rows = [
        {"position": item.source_position, "content": item.model_dump(exclude={"source_position"})}
        for item in body.items
    ]
    data = json.dumps(rows, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return data, hashlib.sha256(data).hexdigest()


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


async def _replay(db, kb_id, actor, request_key, args):
    job = await db.scalar(
        select(QAJob).where(
            QAJob.kb_id == kb_id, QAJob.actor_id == actor, QAJob.request_key == request_key
        )
    )
    if job is None:
        return None
    if any(job.args.get(key) != args[key] for key in ("mode", "source", "fingerprint")):
        raise qa.conflict("请求键已用于其他导入")
    return {"task_id": job.id, "status": job.status}


async def submit(runtime, kb_id, principal, body: QAImportRequest):
    try:
        filename = (
            checked_text(body.file_name.replace("\\", "/").rsplit("/", 1)[-1].strip()) or "批量导入"
        )
    except ValueError as exc:
        raise KnowledgeError.from_code("KB_VALIDATION_ERROR", status_code=422) from exc
    data, fingerprint = await asyncio.to_thread(_encode, body)
    actor = principal.actor_id
    identity = uuid4()
    key = f"kb/{kb_id}/qa-import/{identity}.json"
    args = {
        "mode": body.mode,
        "source": filename,
        "fingerprint": fingerprint,
        "key": key,
        "total": len(body.items),
    }
    async with runtime.database.async_session() as db, db.begin():
        lib = await qa.library(db, kb_id, principal, write=True)
        # 先读活动任务再查幂等键，相同请求在两个查询之间提交也应复用原任务。
        active = await db.scalar(qa.active_operation(kb_id).with_only_columns(QAJob.kind))
        if replay := await _replay(db, kb_id, actor, body.idempotency_key, args):
            return replay
        qa.check_idle(active)
        args.update(
            base_version=lib.version,
            dataset=str(lib.dataset_id),
            generation=str(lib.generation),
            embedding_id=str(lib.embedding_id),
        )
        # 上传中断时也能回收对象。登记清理记录不占导入名额，上传期间不持有数据库事务。
        db.add(
            QAJob(
                id=identity,
                kb_id=kb_id,
                actor_id=actor,
                kind="cleanup",
                args={"key": key},
                next_at=utcnow_naive() + timedelta(seconds=UNCLAIMED_SECONDS),
            )
        )
    try:
        await KnowledgeFileStorage(runtime.storage).upload(key, data, "application/json")
    except Exception as exc:
        raise KnowledgeError.from_code("KB_HTTP_UNAVAILABLE") from exc
    try:
        async with runtime.database.async_session() as db, db.begin():
            now = utcnow_naive()
            accepted = await db.scalar(
                update(QAJob)
                .where(
                    QAJob.id == identity,
                    QAJob.kind == "cleanup",
                    QAJob.status == "pending",
                    QAJob.next_at > now,
                    select(QASettings.kb_id)
                    .join(Knowledge, Knowledge.id == QASettings.kb_id)
                    .where(
                        Knowledge.status != 2,
                        QASettings.kb_id == kb_id,
                        QASettings.dataset_id == lib.dataset_id,
                        QASettings.generation == lib.generation,
                        QASettings.version == lib.version,
                    )
                    .exists(),
                )
                .values(
                    kind="import",
                    args=args,
                    request_key=body.idempotency_key,
                    next_at=now,
                    progress=initial(len(body.items)),
                )
                .returning(QAJob.id)
                .execution_options(synchronize_session=False)
            )
            if accepted is None:
                if replay := await _replay(db, kb_id, actor, body.idempotency_key, args):
                    return replay
                raise qa.conflict("知识库已变化，请刷新后重试")
    except IntegrityError as exc:
        if getattr(exc.orig, "sqlstate", None) != "23505":
            raise
        async with runtime.database.async_session() as db:
            if replay := await _replay(db, kb_id, actor, body.idempotency_key, args):
                return replay
        raise qa.conflict("当前库正在导入或切换嵌入模型，请稍后再试") from exc
    return {"task_id": identity, "status": "pending"}


async def status(db, kb_id, principal, task_id=None):
    await qa.library(db, kb_id, principal, write=True)
    if task_id is None:
        job = await db.scalar(qa.active_operation(kb_id))
        return {
            "task_id": job.id if job else None,
            "is_reembedding": job is not None and job.kind == "rebuild",
        }
    job = await db.scalar(
        select(QAJob).where(
            QAJob.kb_id == kb_id, QAJob.id == task_id, QAJob.kind.in_(("import", "rebuild"))
        )
    )
    if not job:
        raise qa.missing()
    result = {"task_id": job.id, "status": job.status, "is_reembedding": job.kind == "rebuild"}
    if job.kind == "rebuild":
        return {
            **result,
            "processed": job.progress.get("processed", 0),
            "total": job.args.get("total", 0),
            "message": job.progress.get("error"),
        }
    return {**result, "mode": job.args["mode"], **job.progress}
