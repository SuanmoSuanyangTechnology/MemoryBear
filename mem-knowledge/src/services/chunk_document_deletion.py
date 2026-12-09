"""删除文档时先从业务可见范围撤下，然后恢复搜索和文件清理。"""

from __future__ import annotations

import asyncio
import logging
import uuid

from sqlalchemy import select

from ..application.runtime import ProcessRuntime
from ..errors import KnowledgeError
from ..models.owned import Chunk, Document, Knowledge
from ..repositories.chunks import (
    chunk_rows,
    document_for_update,
    outstanding,
    retire,
)
from ..tasks.dispatch import TaskDispatcher
from ..utils.datetime_utils import utcnow_naive
from . import document as documents
from .chunk_batches import cancel_batch
from .knowledge_file_storage import KnowledgeFileStorage

logger = logging.getLogger(__name__)


def request_deletion(db, kb_id: uuid.UUID, doc_id: uuid.UUID) -> None:
    document = document_for_update(db, doc_id, kb_id)
    if document is None:
        return
    if document.chunks_delete_requested_at is None:
        document.chunks_delete_requested_at = utcnow_naive()
        document.run = 2
        cancel_batch(db, document)
    db.flush()
    for chunk in db.scalars(
        chunk_rows(doc_id)
        .where(Chunk.deleted.is_(False))
        .order_by(Chunk.chunk_id)
        .with_for_update()
    ):
        retire(chunk)


async def _cleanup_snapshot(runtime, kb_id, doc_id):
    async with runtime.database.async_session() as db:
        document = await db.get(Document, doc_id)
        if document is None or document.kb_id != kb_id or not document.chunks_delete_requested_at:
            return None
        knowledge = await db.get(Knowledge, kb_id)
        if knowledge is None:
            raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND")
        return await documents.build_document_deletion_snapshot(db, document, knowledge)


async def finish_deletion(runtime: ProcessRuntime, kb_id: uuid.UUID, doc_id: uuid.UUID) -> None:
    snapshot = await _cleanup_snapshot(runtime, kb_id, doc_id)
    if snapshot is None:
        return

    async def delete_search():
        await documents.delete_document_search_data(
            await runtime.elasticsearch.client(),
            kb_id,
            doc_id,
            keep_projection_markers=True,
        )

    async def refresh_assets():
        refreshed = await _cleanup_snapshot(runtime, kb_id, doc_id)
        if refreshed is None:
            return documents.DocumentDeletionSnapshot(doc_id, kb_id, snapshot.parser_config, ())
        return refreshed

    async def delete_records(current):
        async with runtime.database.async_session() as db:
            if await db.get(Document, doc_id) is None:
                return
            pages = await documents.delete_document_records(db, current)
        from .wiki.execution import publish_pages

        try:
            await asyncio.to_thread(publish_pages, runtime, kb_id, pages)
        except Exception:
            logger.exception("删除文档后的 Wiki 清理派发失败 document_id=%s", doc_id)

    await documents.delete_document_resources(
        snapshot,
        redis=await runtime.redis.client(),
        dispatcher=TaskDispatcher(runtime=runtime),
        storage=KnowledgeFileStorage(runtime.storage),
        delete_search=delete_search,
        refresh_assets=refresh_assets,
        delete_records=delete_records,
    )


async def wait_for_deletion(runtime: ProcessRuntime, kb_id: uuid.UUID, doc_id: uuid.UUID) -> None:
    deadline = asyncio.get_running_loop().time() + runtime.settings.kb_chunk_legacy_wait_seconds
    while True:
        async with runtime.database.async_session() as db:
            statuses = set(
                await db.scalars(
                    select(Chunk.index_status)
                    .where(
                        Chunk.document_id == doc_id,
                        outstanding(),
                    )
                    .distinct()
                )
            )
        if not statuses:
            await finish_deletion(runtime, kb_id, doc_id)
            return
        if "failed" in statuses or asyncio.get_running_loop().time() >= deadline:
            raise KnowledgeError.from_code("KB_SEARCH_UNAVAILABLE", http_status_override=503)
        await asyncio.sleep(0.1)


def resume_deletions(runtime: ProcessRuntime) -> None:
    with runtime.database.sync_session() as db:
        docs = db.execute(
            select(Document.kb_id, Document.id)
            .where(
                Document.chunks_delete_requested_at.is_not(None),
                ~select(Chunk.chunk_id)
                .where(Chunk.document_id == Document.id, outstanding())
                .exists(),
            )
            .order_by(Document.chunks_delete_requested_at, Document.id)
            .limit(10)
        ).all()
    for kb_id, doc_id in docs:
        try:
            runtime.run_async(lambda kb=kb_id, doc=doc_id: finish_deletion(runtime, kb, doc))
        except Exception:
            logger.exception("恢复文档删除失败 document_id=%s", doc_id)
