"""单条问答在请求内同步索引。先准备候选，确认可查询后用短事务发布。"""

import asyncio
import logging
from uuid import UUID, uuid4

from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from ...api.schemas.qa_entries import QAContent, normalized
from ...errors import KnowledgeError
from ...models.owned import QAEntry
from ...rag.qa import index
from ...repositories import qa
from ...utils.datetime_utils import utcnow_naive
from .builds import embedding_snapshot, projection

logger = logging.getLogger(__name__)


async def listing(db, kb_id, principal, keyword, enabled, page, pagesize):
    lib = await qa.library(db, kb_id, principal)
    stmt = qa.readable_entries(lib, keyword, enabled)
    total, active = (
        await db.execute(
            select(func.count(), func.count().filter(QAEntry.is_enabled)).where(lib.active)
        )
    ).one()
    count = await db.scalar(select(func.count()).select_from(stmt.order_by(None).subquery()))
    items = await db.scalars(stmt.offset((page - 1) * pagesize).limit(pagesize))
    return {
        "items": [qa.serialize(row, kb_id) for row in items],
        "page": {
            "page": page,
            "pagesize": pagesize,
            "total": count,
            "has_next": page * pagesize < count,
        },
        "total_all": total,
        "total_enabled": active,
        "total_disabled": total - active,
    }


async def _save(db, lib, row, values):
    await qa.advance(db, lib)
    if values is None:
        db.add(row)
        await db.flush()
        return row
    current = await db.scalar(
        update(QAEntry)
        .where(lib.active, QAEntry.id == row.id, QAEntry.row_version == row.row_version)
        .values(**values)
        .returning(QAEntry)
        .execution_options(populate_existing=True, synchronize_session=False)
    )
    if current is None:
        raise qa.conflict("expected_row_version 已过期")
    return current


async def _cleanup(runtime, lib, actor, args):
    """同步回收旧修订或本次未发布的候选。断网时只补偿垃圾清理，不补写业务数据。"""
    try:
        await index.cleanup(await runtime.elasticsearch.client(), **args)
    except Exception:
        logger.warning("问答旧修订清理等待重试 kb_id=%s", lib.kb_id, exc_info=True)
        try:
            async with runtime.database.async_session() as db, db.begin():
                if await qa.load_library(db, lib.kb_id):
                    qa.stage(db, lib.kb_id, actor, "cleanup", args)
        except Exception:
            # 仅涉及不生效的旧数据，不能掩盖原提交结果。
            logger.exception("问答清理登记失败 kb_id=%s entry_id=%s", lib.kb_id, args["entry_id"])


async def _restore_if_current(runtime, lib, entry_id, revision, originals):
    if not originals:
        return
    # 并发提交可能已停用、删除或改写这条问答。只恢复仍然有效的旧修订。
    async with runtime.database.async_session() as db:
        current = await qa.load_library(db, lib.kb_id)
        if (
            not current
            or current.generation != lib.generation
            or not await db.scalar(
                select(QAEntry.id).where(
                    lib.active,
                    QAEntry.id == entry_id,
                    QAEntry.row_version == revision,
                    QAEntry.is_enabled,
                )
            )
        ):
            return
    await index.restore(await runtime.elasticsearch.client(), originals)


async def _publish(runtime, db, lib, actor, row, values=None):
    candidate = projection(row) | (values or {})
    enabled = candidate["is_enabled"]
    revision = candidate["row_version"]
    # 同一行版本可能有两个并发编辑。临时写入按请求隔离，失败者不得清理胜方的问法。
    attempt = uuid4().hex
    scope = {"index": lib.index_name, "entry_id": str(row.id)}
    rollback = scope | {
        "attempt": attempt,
        "revision": revision,
        "units": 1
        if lib.question_index_mode == "combined"
        else 1 + len(candidate["similar_questions"]),
    }
    if enabled:
        model = await embedding_snapshot(db, lib)
    identity = row.id
    originals = []
    await db.commit()
    try:
        if enabled:
            await index.write(runtime, lib, model, [candidate], attempt=attempt)
        elif values and row.is_enabled:
            client = await runtime.elasticsearch.client()
            originals = await index.snapshot(client, lib, identity, revision - 1)
            await index.remove_before(client, lib.index_name, identity, revision)
    except (Exception, asyncio.CancelledError) as exc:
        if enabled:
            await _cleanup(runtime, lib, actor, rollback)
        else:
            await _restore_if_current(runtime, lib, identity, revision - 1, originals)
        if isinstance(exc, (KnowledgeError, asyncio.CancelledError)):
            raise
        raise KnowledgeError.from_code("KB_HTTP_UNAVAILABLE") from exc

    committing = False
    try:
        async with db.begin():
            current = await _save(db, lib, row, values)
            result = qa.serialize(current, lib.kb_id)
            committing = True
    except (Exception, asyncio.CancelledError) as exc:
        # 提交回执丢失时，PG 可能已经生效，不能误删正在服务的候选。
        if enabled and not committing:
            await _cleanup(runtime, lib, actor, rollback)
        elif not enabled:
            await _restore_if_current(runtime, lib, identity, revision - 1, originals)
        if isinstance(exc, IntegrityError) and getattr(exc.orig, "sqlstate", None) == "23505":
            raise qa.conflict("标准问已存在") from exc
        raise
    if enabled and revision > 1:
        await _cleanup(runtime, lib, actor, scope | {"before": revision})
    return result


async def create(runtime, db, kb_id, principal, body):
    lib = await qa.library(db, kb_id, principal, write=True)
    row = qa.new_entry(lib, principal.actor_id, body)
    if await db.scalar(
        select(QAEntry.id).where(lib.active, QAEntry.question_key == row.question_key)
    ):
        raise qa.conflict("标准问已存在")
    return await _publish(runtime, db, lib, principal.actor_id, row)


async def mutate(
    runtime,
    db,
    kb_id: UUID,
    principal,
    entry_id,
    version,
    *,
    changes=None,
    delete=False,
    retry=False,
):
    lib = await qa.library(db, kb_id, principal, write=True)
    row = await qa.get_entry(db, lib, entry_id)
    if version != row.row_version:
        raise qa.conflict("expected_row_version 已过期")
    before = {key: getattr(row, key) for key in QAContent.model_fields}
    try:
        content = QAContent.model_validate(before | (changes or {}))
    except ValidationError as exc:
        raise KnowledgeError.from_code(
            "KB_VALIDATION_ERROR", status_code=422, diagnostic="标准问、相似问或反例重复或冲突"
        ) from exc
    if retry and (not row.is_enabled or row.index_status != "failed"):
        raise qa.conflict("仅可重试旧版未成功的启用条目")
    values = content.model_dump()
    if not delete and values == before and row.index_status in ("ready", "disabled"):
        return qa.serialize(row, kb_id)
    changed = any(value != before[key] for key, value in values.items() if key != "is_enabled")
    values.update(
        question_key=normalized(content.standard_question),
        row_version=version + 1,
        content_revision=row.content_revision + int(changed),
        updated_at=utcnow_naive(),
        updated_by=principal.actor_id,
        index_error=None,
    )
    if delete:
        values.update(deleted_at=utcnow_naive(), is_enabled=False)
    values["index_status"] = "ready" if values["is_enabled"] else "disabled"
    result = await _publish(runtime, db, lib, principal.actor_id, row, values)
    if delete:
        return {"id": entry_id, "deleted": True}
    return result
