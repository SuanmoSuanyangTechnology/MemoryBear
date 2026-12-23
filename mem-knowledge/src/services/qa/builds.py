"""追加分批生效，覆盖和重建只在最后一次条件更新时切换。"""

import asyncio
import json
import logging
from dataclasses import replace
from itertools import batched
from uuid import UUID, uuid5

from sqlalchemy import func, select, update

from ...api.schemas.qa_entries import QAContent
from ...errors import KnowledgeError
from ...errors.model_errors import ModelRole
from ...integrations.model.errors import ModelInvokeFailedError
from ...models.owned import Knowledge, QAEntry, QAJob
from ...rag.qa import index
from ...repositories import qa
from ...repositories.qa_jobs import record
from ...utils.datetime_utils import utcnow_naive
from ..knowledge_file_storage import KnowledgeFileStorage
from ..knowledge_retrieval_preparation import KnowledgeRetrievalPreparation
from .files import MAX_ERRORS, issue

logger = logging.getLogger(__name__)
PAGE_SIZE = 100
RETAIN_SECONDS = 24 * 60 * 60


async def embedding_snapshot(db, lib):
    if not lib.embedding_id:
        raise KnowledgeError.from_code("KB_RETRIEVAL_EMBEDDING_MODEL_NOT_CONFIGURED")
    return await KnowledgeRetrievalPreparation._snapshot_model(
        db,
        lib.embedding_id,
        lib.tenant_id,
        model_role=ModelRole.EMBEDDING,
    )


def projection(row):
    return {
        "id": row.id,
        "row_version": row.row_version,
        **{k: getattr(row, k) for k in QAContent.model_fields},
    }


def _target(lib, job):
    if job.kind == "rebuild":
        return replace(
            lib,
            generation=UUID(job.args["generation"]),
            embedding_id=UUID(job.args["embedding_id"]),
            **job.args["config"],
        )
    if job.args["mode"] == "replace":
        return replace(lib, dataset_id=job.id, generation=job.id)
    return lib


def _guard(lib, job):
    if not lib or str(lib.dataset_id) != job.args["dataset"]:
        raise qa.conflict("原知识库已删除或已被替换")
    if job.kind == "import" and (
        job.args["embedding_id"] != str(lib.embedding_id)
        or job.args["generation"] != str(lib.generation)
    ):
        raise qa.conflict("问答库检索配置已变化")
    if job.args.get("mode") != "append" and lib.version != job.args["base_version"]:
        raise qa.conflict("处理期间库内容发生变化，未切换数据")


async def rebuild(runtime, lib, target, model, job=None):
    last = None
    count = 0
    while True:
        async with runtime.database.async_session() as db:
            stmt = select(QAEntry).where(target.active, QAEntry.is_enabled).order_by(QAEntry.id)
            if last:
                stmt = stmt.where(QAEntry.id > last)
            page = [projection(row) for row in await db.scalars(stmt.limit(PAGE_SIZE))]
        if not page:
            break
        count += await index.write(runtime, target, model, page)
        last = page[-1]["id"]
        async with runtime.database.async_session() as db, db.begin():
            if await qa.load_library(db, lib.kb_id) != lib:
                raise qa.conflict("保存期间库内容已变化，请重新提交配置")
            if job is not None:
                await record(db, job, progress={"indexed": count})
    await _check_index(runtime, target)


async def _existing(db, lib, rows):
    keys = [row.question_key for _, row in rows]
    if not keys:
        return {}
    return {
        r.question_key: r
        for r in await db.scalars(select(QAEntry).where(lib.active, QAEntry.question_key.in_(keys)))
    }


def _failure(progress, pos, field, message, *, conflict=False):
    progress["conflict_count" if conflict else "failed_count"] += 1
    if len(progress["errors"]) < MAX_ERRORS:
        progress["errors"].append(issue(pos, field, message))


def _skip_existing(rows, existing, progress):
    create = []
    for pos, row in rows:
        stored = existing.get(row.question_key)
        if stored is None:
            create.append((pos, row))
        elif all(getattr(stored, key) == getattr(row, key) for key in QAContent.model_fields):
            progress["skipped_count"] += 1
        else:
            _failure(
                progress,
                pos,
                "standard_question",
                "同一标准问已有其他内容或状态，已保留原条目",
                conflict=True,
            )
    return create


async def _write_batch(runtime, job, target, model, candidates, progress):
    if not candidates:
        return []
    try:
        await index.write(runtime, target, model, [projection(row) for _, row in candidates])
        return candidates
    except (ValueError, ModelInvokeFailedError) as exc:
        # 模型限流、网络与 ES 整体故障走任务级重试，避免按行放大故障流量。
        if job.args["mode"] == "replace" or (
            isinstance(exc, ModelInvokeFailedError)
            and (exc.retryable or exc.http_status not in (400, 413, 422))
        ):
            raise
        # 追加时隔离坏行，避免整批成功的答案被同一批的一条超长文本挡住。
        if len(candidates) == 1:
            pos, row = candidates[0]
            _failure(progress, pos, "row", "导入失败，请检查内容和模型后重试")
            return []
        mid = len(candidates) // 2
        left = await _write_batch(runtime, job, target, model, candidates[:mid], progress)
        right = await _write_batch(runtime, job, target, model, candidates[mid:], progress)
        return left + right


async def _import(runtime, job, lib, target, model):
    content = await KnowledgeFileStorage(runtime.storage).download(job.args["key"])
    items = await asyncio.to_thread(json.loads, content)
    progress = job.progress.copy()
    append = job.args["mode"] == "append"
    if len(items) != progress["total"] or not items:
        raise qa.conflict("预览数据不完整")
    if progress["processed"] < progress["total"]:
        progress.update(stage="indexing", message="正在导入问答")
        async with runtime.database.async_session() as db, db.begin():
            await record(db, job, progress=progress)
    for page in batched(items[progress["processed"] :], PAGE_SIZE):
        candidates = []
        for item in page:
            if item.get("duplicate"):
                progress["skipped_count"] += 1
                continue
            pos = item["position"]
            row = qa.new_entry(
                target,
                job.actor_id,
                QAContent.model_validate(item["content"]),
                source=job.args["source"],
                entry_id=uuid5(job.id, str(pos)),
            )
            candidates.append((pos, row))
        if append:
            async with runtime.database.async_session() as db:
                candidates = _skip_existing(
                    candidates, await _existing(db, lib, candidates), progress
                )
        ready = await _write_batch(runtime, job, target, model, candidates, progress)
        async with runtime.database.async_session() as db, db.begin():
            _guard(await qa.load_library(db, job.kb_id), job)
            if append and ready:
                await qa.advance(db, lib)
                # 写入时再次比对，保护向量化期间新建的同名条目。
                ready = _skip_existing(ready, await _existing(db, lib, ready), progress)
                progress["success_count"] += len(ready)
            db.add_all(row for _, row in ready)
            await db.flush()
            if append:
                published = {row.id for _, row in ready}
                for _, row in candidates:
                    if row.id not in published and row.is_enabled:
                        qa.stage(
                            db,
                            lib.kb_id,
                            job.actor_id,
                            "cleanup",
                            {
                                "index": lib.index_name,
                                "entry_id": str(row.id),
                                "before": 2,
                            },
                        )
            progress["processed"] += len(page)
            if progress["processed"] == progress["total"]:
                progress.update(stage="committing", message="正在保存导入结果")
            await record(db, job, progress=progress)
    return progress


async def _check_index(runtime, target):
    async with runtime.database.async_session() as db:
        count = (
            func.count()
            if target.question_index_mode == "combined"
            else func.sum(1 + func.jsonb_array_length(QAEntry.similar_questions))
        )
        expected = await db.scalar(select(count).where(target.active, QAEntry.is_enabled)) or 0
    if expected:
        client = await runtime.elasticsearch.client()
        response = await client.count(index=target.index_name)
        if response["_shards"]["failed"] or response["count"] != expected:
            raise qa.conflict("问法数量校验未通过，原有内容保持不变")


async def _publish(db, job, lib, target):
    if job.kind == "rebuild":
        changed = await db.scalar(
            update(Knowledge)
            .where(
                Knowledge.id == lib.kb_id,
                Knowledge.status != 2,
                Knowledge.embedding_id == lib.embedding_id,
            )
            .values(embedding_id=target.embedding_id, updated_at=utcnow_naive())
            .returning(Knowledge.id)
        )
        if not changed:
            raise qa.conflict("原模型已变更")
        lib = replace(lib, embedding_id=target.embedding_id)
    await activate(db, lib, target, job.actor_id)


async def activate(db, lib, target, actor):
    """切换检索代次，期间有条目写入或库配置变化时整次撤回。"""
    await qa.advance(
        db,
        lib,
        expected_version=True,
        dataset_id=target.dataset_id,
        generation=target.generation,
        rebuild_id=None,
        **target.config,
    )
    if target.dataset_id == lib.dataset_id:
        await db.execute(
            update(QAEntry)
            .where(
                target.active,
                QAEntry.is_enabled,
                QAEntry.index_status != "ready",
            )
            .values(index_status="ready", index_error=None)
        )
    cleanup = {"drop_generation": str(lib.generation)}
    if target.dataset_id != lib.dataset_id:
        cleanup["drop_dataset"] = str(lib.dataset_id)
    qa.stage(db, lib.kb_id, actor, "cleanup", cleanup, delay=RETAIN_SECONDS)


async def run(runtime, job):
    async with runtime.database.async_session() as db:
        lib = await qa.load_library(db, job.kb_id)
        _guard(lib, job)
        target = _target(lib, job)
        model = await embedding_snapshot(db, target)
    if job.kind == "rebuild":
        await rebuild(runtime, lib, target, model, job)
        progress = {}
    else:
        progress = await _import(runtime, job, lib, target, model)
        if target.generation != lib.generation:
            await _check_index(runtime, target)
    state = "succeeded"
    async with runtime.database.async_session() as db, db.begin():
        if target.generation != lib.generation:
            await _publish(db, job, lib, target)
        if job.kind == "import":
            if job.args["mode"] == "replace":
                progress["success_count"] = progress["total"] - progress["skipped_count"]
            if progress["failed_count"] or progress["conflict_count"]:
                state = "partially_succeeded" if progress["success_count"] else "failed"
            progress.update(
                stage="finished",
                message={
                    "succeeded": "导入完成",
                    "partially_succeeded": "部分问答未导入，请查看明细",
                    "failed": "导入未生效，请查看明细",
                }[state],
            )
            qa.stage(db, lib.kb_id, job.actor_id, "cleanup", {"key": job.args["key"]})
        await record(db, job, status=state, progress=progress)
    return state


async def abandon(db, job, exc):
    reason = (
        exc.diagnostic
        if isinstance(exc, KnowledgeError) and exc.diagnostic
        else "问答处理失败，请重试"
    )
    if job.kind == "rebuild":
        qa.stage(
            db, job.kb_id, job.actor_id, "cleanup", {"drop_generation": job.args["generation"]}
        )
        return "failed", {"error": reason}
    cleanup = {"key": job.args["key"]}
    if job.args["mode"] == "replace":
        cleanup.update(drop_dataset=str(job.id), drop_generation=str(job.id))
    qa.stage(db, job.kb_id, job.actor_id, "cleanup", cleanup)
    progress = dict(await db.scalar(select(QAJob.progress).where(QAJob.id == job.id)))
    progress.update(stage="finished", message=reason)
    progress["failed_count"] = progress["total"] - sum(
        progress[f"{key}_count"] for key in ("success", "skipped", "conflict")
    )
    return ("partially_succeeded" if progress["success_count"] else "failed"), progress
