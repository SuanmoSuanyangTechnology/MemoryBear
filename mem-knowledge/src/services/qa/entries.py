"""问答管理。异步工作和业务写入一同落库，客户端根据索引状态决定是否继续轮询。"""

from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import func, select, update
from sqlalchemy.exc import IntegrityError

from ...api.schemas.qa_entries import QAContent, normalized
from ...errors import KnowledgeError
from ...models.owned import QAEntry
from ...repositories import qa
from ...utils.datetime_utils import utcnow_naive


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


def queue_index(db, lib, row):
    qa.stage(
        db,
        lib.kb_id,
        row.updated_by,
        "index",
        {
            "id": str(row.id),
            "revision": row.row_version,
            "generation": str(lib.generation),
        },
    )


def _duplicate(exc):
    return getattr(exc.orig, "sqlstate", None) == "23505"


async def create(db, kb_id, principal, body):
    lib = await qa.library(db, kb_id, principal, write=True)
    row = qa.new_entry(lib, principal.actor_id, body)
    await qa.advance(db, lib)
    db.add(row)
    if row.is_enabled:
        queue_index(db, lib, row)
    try:
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if _duplicate(exc):
            raise qa.conflict("标准问已存在") from exc
        raise
    return qa.serialize(row, kb_id)


async def mutate(
    db, kb_id: UUID, principal, entry_id, version, *, changes=None, delete=False, retry=False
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
        raise qa.conflict("仅可重试索引失败的启用条目")
    if not retry and not delete and content.model_dump() == before:
        return qa.serialize(row, kb_id)
    values = content.model_dump()
    # 索引用行版本隔离迟到写入，内容修订只在问答文本或问法改变时递增。
    content_changed = any(
        value != before[key] for key, value in values.items() if key != "is_enabled"
    )
    values.update(
        question_key=normalized(content.standard_question),
        row_version=version + 1,
        content_revision=row.content_revision + int(content_changed),
        updated_at=utcnow_naive(),
        updated_by=principal.actor_id,
        index_error=None,
    )
    if delete:
        values.update(deleted_at=utcnow_naive(), is_enabled=False)
    values["index_status"] = "pending" if values["is_enabled"] else "disabled"
    await qa.advance(db, lib)
    try:
        current = await db.scalar(
            update(QAEntry)
            .where(lib.active, QAEntry.id == entry_id, QAEntry.row_version == version)
            .values(**values)
            .returning(QAEntry)
            .execution_options(populate_existing=True, synchronize_session=False)
        )
        if current is None:
            raise qa.conflict("expected_row_version 已过期")
        if current.is_enabled:
            queue_index(db, lib, current)
        else:
            qa.stage(
                db,
                lib.kb_id,
                principal.actor_id,
                "cleanup",
                {
                    "index": lib.index_name,
                    "entry_id": str(entry_id),
                    "before": current.row_version,
                },
            )
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if _duplicate(exc):
            raise qa.conflict("标准问已存在") from exc
        raise
    if delete:
        return {"id": entry_id, "deleted": True}
    return qa.serialize(current, kb_id)
