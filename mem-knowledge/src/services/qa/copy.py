"""为问答库复制独立的条目和检索数据，副本准备完成后一次提交。"""

import asyncio
import logging
from dataclasses import replace
from uuid import uuid4, uuid5

from sqlalchemy import select

from ...api.schemas.qa_entries import QARecord
from ...errors import KnowledgeError
from ...models.owned import Knowledge, KnowledgeType, PermissionType, QAEntry, QASettings
from ...parser_configuration.api import create_configuration
from ...rag.qa import index
from ...repositories import knowledge as repo
from ...repositories import qa
from ...repositories.parser_configuration import AsyncParserConfigurationRepository
from ..knowledge import _conflict
from ..knowledge_copy import choose_copy_name
from ..knowledge_v1 import project_knowledges
from . import builds, library

logger = logging.getLogger(__name__)


async def _pages(db, source, target, actor):
    last = None
    while True:
        stmt = select(QAEntry).where(source.active).order_by(QAEntry.id)
        if last is not None:
            stmt = stmt.where(QAEntry.id > last)
        page = []
        for original in await db.scalars(stmt.limit(builds.PAGE_SIZE)):
            last = original.id
            fields = {key: getattr(original, key) for key in QARecord.model_fields}
            row = qa.new_entry(
                target,
                actor,
                QARecord(**fields),
                source=original.source,
                entry_id=uuid5(target.kb_id, str(original.id)),
            )
            row.updated_at = original.updated_at
            page.append(row)
        if not page:
            return
        yield page


async def _build(runtime, db, source, target, actor):
    model = await builds.embedding_snapshot(db, target)
    await db.commit()
    async for page in _pages(db, source, target, actor):
        if await qa.load_library(db, source.kb_id) != source:
            raise qa.conflict("原库有更新，请重新复制")
        await db.commit()
        await index.write(runtime, target, model, [builds.projection(row) for row in page])


async def _save(db, principal, source, target, fields):
    item = repo.stage_knowledge_copy(db, fields)
    config = create_configuration({"type": "qa"})
    await AsyncParserConfigurationRepository(db).write_knowledge(item, lambda _: config, lock=False)
    item.parser_id = None
    await db.flush()
    db.add(
        QASettings(
            kb_id=target.kb_id,
            workspace_id=principal.workspace_id,
            tenant_id=principal.tenant_id,
            dataset_id=target.dataset_id,
            generation=target.generation,
            **target.config,
        )
    )
    await db.flush()
    async for page in _pages(db, source, target, principal.actor_id):
        db.add_all(page)
        await db.flush()
    # 在提交前才检查名称；复制条目、调用模型和写 ES 不占用工作空间的名称锁。
    await repo.lock_knowledge_copy_names_async(db, principal.workspace_id)
    if await db.scalar(
        select(Knowledge.id)
        .where(
            Knowledge.workspace_id == principal.workspace_id,
            Knowledge.status == 1,
            Knowledge.name == fields["name"],
            Knowledge.id != target.kb_id,
        )
        .limit(1)
    ):
        raise _conflict(fields["name"])
    if fields["parent_id"] != principal.workspace_id:
        folder = await repo.get_knowledge_by_id_in_workspace_async(
            db, fields["parent_id"], principal.workspace_id
        )
        if not folder or folder.type != KnowledgeType.FOLDER or folder.status != 1:
            raise KnowledgeError.from_code("KB_KNOWLEDGE_COPY_PARENT_INVALID")
    if await qa.library(db, source.kb_id, principal, write=True) != source:
        raise qa.conflict("原库有更新，请重新复制")
    return (await project_knowledges(db, [item]))[0]


async def copy_library(db, owner, principal, runtime, name):
    source = await qa.library(db, owner.id, principal, write=True)
    name = (name or "").strip()
    if not name:
        prefix = owner.name[:43]
        occupied = await repo.get_knowledge_copy_names_async(db, principal.workspace_id, prefix)
        name = choose_copy_name(prefix, occupied)
    library.validate_fields({"name": name})
    if len(name) > 50:
        raise KnowledgeError.from_code(
            "KB_VALIDATION_ERROR", status_code=422, diagnostic="名称最多 50 字"
        )
    if await repo.get_knowledge_by_name_async(db, name, principal.workspace_id):
        raise _conflict(name)
    fields = {
        "id": uuid4(),
        "name": name,
        "description": owner.description,
        "avatar": owner.avatar,
        "workspace_id": principal.workspace_id,
        "created_by": principal.actor_id,
        "type": "QA",
        "permission_id": PermissionType.Private,
        "status": owner.status,
        "parent_id": owner.parent_id or principal.workspace_id,
        "parser_id": None,
        "embedding_id": owner.embedding_id,
        "llm_id": owner.llm_id,
        "reranker_id": owner.reranker_id,
    }
    fields.update(await library.resolve_models(db, principal, fields, runtime, create=True))
    target = replace(
        source,
        kb_id=fields["id"],
        generation=uuid4(),
        dataset_id=uuid4(),
        embedding_id=fields["embedding_id"],
        version=1,
    )
    try:
        await _build(runtime, db, source, target, principal.actor_id)
        data = await _save(db, principal, source, target, fields)
    except (Exception, asyncio.CancelledError) as exc:
        await db.rollback()
        try:
            await index.drop_index(
                await runtime.elasticsearch.client(), target.kb_id, target.generation
            )
        except Exception:
            logger.exception("回收未发布的问答副本失败 kb_id=%s", target.kb_id)
        if isinstance(exc, (KnowledgeError, asyncio.CancelledError)):
            raise
        raise KnowledgeError.from_code("KB_HTTP_UNAVAILABLE") from exc
    await db.commit()
    return data
