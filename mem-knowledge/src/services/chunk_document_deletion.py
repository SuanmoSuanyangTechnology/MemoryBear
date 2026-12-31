"""按文档登记异步清理。请求不读分块表，完成凭据独立于已删除的文档。"""

from __future__ import annotations

import asyncio
import logging
import re
import uuid
from datetime import timedelta
from typing import Any

from sqlalchemy import case, or_, select, update
from sqlalchemy.orm import Session

from ..application.runtime import ProcessRuntime
from ..errors import KnowledgeError
from ..models.owned import Chunk, ChunkCleanup, ChunkIndexBuild, Document, Knowledge
from ..processing import state as processing
from ..rag.knowledge_graph import GraphPipeline, is_graph_enabled, resolve_graph_pipeline
from ..rag.vdb.snapshot import require_complete
from ..rag.vdb.vector_store import collection_name_for_knowledge
from ..repositories.chunks import database_now, document_for_update
from ..tasks.dispatch import TaskDispatcher
from ..utils.datetime_utils import utcnow_naive
from . import document as documents
from .chunk_indexing import physical_id
from .document_batch import write_groups
from .knowledge_file_storage import KnowledgeFileStorage

logger = logging.getLogger(__name__)
LEASE_SECONDS = 300
PAGE_SIZE = 500


def _withdrawal_values() -> dict[str, Any]:
    # 不能调用逐行撤销分块的 cancel_batch。整篇由删除标记立即撤下。
    return {
        "chunks_delete_requested_at": utcnow_naive(),
        "run": 2,
        "active_batch_id": None,
        "active_batch_mode": None,
        "active_batch_sealed_at": None,
        "active_batch_handoffs": [],
        "pending_handoffs": [],
        "chunks_handoff_retry_at": None,
    }


def request_deletions(
    db: Session, kb_id: uuid.UUID, document_ids: list[uuid.UUID],
) -> dict[uuid.UUID, str]:
    """Withdraw available documents and register cleanup together. Skip busy rows."""
    live = list(db.scalars(
        select(Document.id).where(
            Document.kb_id == kb_id, Document.id.in_(document_ids),
            Document.chunks_delete_requested_at.is_(None),
        ).with_for_update(key_share=True, skip_locked=True)
    ))
    failures = dict.fromkeys(set(document_ids).difference(live), "KB_DOCUMENT_UNAVAILABLE")

    def register(ids: list[uuid.UUID]) -> None:
        # 与撤下文档和清理登记共用保存点，失败拆批时一起回滚。
        processing.supersede(db, ids, deleting=True)
        db.execute(
            update(Document).where(Document.kb_id == kb_id, Document.id.in_(ids))
            .values(**_withdrawal_values())
        )
        db.add_all(
            ChunkCleanup(document_id=doc_id, knowledge_id=kb_id, stage="pending")
            for doc_id in ids
        )

    failed = write_groups(db, live, register)
    failures.update(dict.fromkeys(failed, "KB_DOCUMENT_DELETE_FAILED"))
    return failures


def request_deletion(db: Session, kb_id: uuid.UUID, doc_id: uuid.UUID) -> None:
    document = document_for_update(db, doc_id, kb_id)
    if document is None:
        return
    if document.chunks_delete_requested_at is None:
        processing.cancel(db, document, deleting=True)
        for name, value in _withdrawal_values().items():
            setattr(document, name, value)
    job = db.get(ChunkCleanup, doc_id, with_for_update=True)
    if job is None:
        db.add(ChunkCleanup(document_id=doc_id, knowledge_id=kb_id, stage="pending"))
    elif job.completed_at is None:
        job.next_at = None
    db.flush()


def _due():
    now = database_now()
    return (
        ChunkCleanup.completed_at.is_(None),
        or_(ChunkCleanup.next_at.is_(None), ChunkCleanup.next_at <= now),
        or_(ChunkCleanup.lease_expires_at.is_(None), ChunkCleanup.lease_expires_at <= now),
    )


def _owned(doc_id, token):
    return (
        ChunkCleanup.document_id == doc_id,
        ChunkCleanup.lease_token == token,
        ChunkCleanup.lease_expires_at > database_now(),
        ChunkCleanup.completed_at.is_(None),
    )


async def _advance(runtime, doc_id, token, stage, **values):
    async with runtime.database.async_session() as db, db.begin():
        result = await db.execute(
            update(ChunkCleanup)
            .where(*_owned(doc_id, token))
            .values(
                stage=stage,
                lease_expires_at=database_now() + timedelta(seconds=LEASE_SECONDS),
                **values,
            )
        )
        if not result.rowcount:
            raise KnowledgeError.from_code("KB_CONFLICT", diagnostic="cleanup superseded")


async def _snapshot(runtime, kb_id, doc_id) -> documents.DocumentDeletionSnapshot | None:
    async with runtime.database.async_session() as db:
        doc = await db.get(Document, doc_id)
        if doc is None or doc.kb_id != kb_id or not doc.chunks_delete_requested_at:
            return None
        kb = await db.get(Knowledge, kb_id)
        if kb is None:
            raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND")
        return await documents.build_document_deletion_snapshot(db, doc, kb)


async def _indexes(runtime, kb_id):
    async with runtime.database.async_session() as db:
        active = await db.scalar(select(Knowledge.chunk_index_name).where(Knowledge.id == kb_id))
        names = {active or collection_name_for_knowledge(kb_id)}
        build = await db.get(ChunkIndexBuild, kb_id)
        if build:
            names.update((build.source_index, build.target_index))
    # 回退或连续换模型后，早于上一代的保留索引也必须清理该文档。
    prefix = collection_name_for_knowledge(kb_id)
    names.add(prefix)
    client = await runtime.elasticsearch.client()
    previous = await client.indices.get_settings(
        index=f"{prefix}_build_*", name="index.uuid", allow_no_indices=True,
    )
    names.update(name for name in previous if re.fullmatch(rf"{prefix}_build_[0-9a-f]{{32}}", name))
    return sorted(names)


async def _fence_issued(runtime, client, index, kb_id, doc_id, token):
    """对已发出的物理 ID 批量写更高版本的空标记，避免旧网络请求复活。"""
    if not await client.indices.exists(index=index):
        return
    last = None
    while True:
        stmt = (
            select(Chunk.chunk_id, Chunk.revision, Chunk.es_issued_slots)
            .where(
                Chunk.document_id == doc_id,
                Chunk.knowledge_id == kb_id,
            )
            .order_by(Chunk.chunk_id)
            .limit(PAGE_SIZE)
        )
        if last is not None:
            stmt = stmt.where(Chunk.chunk_id > last)
        async with runtime.database.async_session() as db:
            rows = (await db.execute(stmt)).all()
        if not rows:
            return
        operations = []
        for key, revision, slots in rows:
            for slot in slots:
                operations.extend(
                    (
                        {
                            "index": {
                                "_index": index,
                                "_id": physical_id(doc_id, key, slot),
                                "version": revision + 2,
                                "version_type": "external_gte",
                            }
                        },
                        {
                            "projection_deleted": True,
                            "content_revision": revision + 1,
                            "metadata": {
                                "document_id": str(doc_id),
                                "knowledge_id": str(kb_id),
                                "doc_id": key,
                                "status": 0,
                            },
                        },
                    )
                )
        if operations:
            await _advance(runtime, doc_id, token, "search")
            result = await client.bulk(operations=operations, refresh=False)
            if len(result["items"]) * 2 != len(operations):
                raise RuntimeError("删除保护记录回执不完整")
            for item in result["items"]:
                value = item["index"]
                require_complete(value, "delete_fence")
                if value.get("error") or value["status"] not in (200, 201):
                    raise RuntimeError(f"删除保护记录失败 status={value['status']}")
        if len(rows) < PAGE_SIZE:
            return
        last = rows[-1][0]


async def finish_deletion(runtime: ProcessRuntime, kb_id: uuid.UUID, doc_id: uuid.UUID) -> None:
    token = uuid.uuid4()
    async with runtime.database.async_session() as db, db.begin():
        job = await db.scalar(
            select(ChunkCleanup)
            .where(
                ChunkCleanup.document_id == doc_id,
                ChunkCleanup.knowledge_id == kb_id,
                *_due(),
            )
            .with_for_update(skip_locked=True)
        )
        if job is None:
            return
        job.lease_token = token
        now = await db.scalar(select(database_now()))
        job.lease_expires_at = now + timedelta(seconds=LEASE_SECONDS)
        job.next_at = None
        attempts = job.attempts
        needs_graph = job.graph_completed_at is None

    try:
        snapshot = await _snapshot(runtime, kb_id, doc_id)
        if snapshot is None:
            raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")

        if (
            needs_graph
            and is_graph_enabled(snapshot.parser_config)
            and resolve_graph_pipeline(snapshot.parser_config) is GraphPipeline.EVIDENCE
        ):
            # 保留任务直到图谱消费方确认撤下。丢消息或进程中断后按文档重发。
            await _advance(runtime, doc_id, token, "graph", graph_requested_at=database_now())
            await documents.dispatch_document_graph_sync(
                TaskDispatcher(runtime=runtime),
                kb_id,
                doc_id,
                snapshot.parser_config,
                document_deleted=True,
            )
            async with runtime.database.async_session() as db, db.begin():
                await db.execute(
                    update(ChunkCleanup)
                    .where(*_owned(doc_id, token))
                    .values(
                        next_at=case(
                            (ChunkCleanup.graph_completed_at.is_(None),
                             database_now() + timedelta(seconds=60)),
                            else_=None,
                        ),
                        lease_token=None,
                        lease_expires_at=None,
                    )
                )
            return

        async def delete_search():
            await _advance(runtime, doc_id, token, "search")
            client = await runtime.elasticsearch.client()
            for index in await _indexes(runtime, kb_id):
                await _fence_issued(runtime, client, index, kb_id, doc_id, token)
                await documents.delete_document_search_data(
                    client,
                    kb_id,
                    doc_id,
                    keep_projection_markers=True,
                    index_name=index,
                )
                if await client.indices.exists(index=index):
                    result = await client.count(
                        index=index,
                        query={
                            "bool": {
                                "filter": [{"term": {"metadata.document_id": str(doc_id)}}],
                                "must_not": [{"term": {"projection_deleted": True}}],
                            }
                        },
                    )
                    require_complete(result, "verify_document_cleanup")
                    if result["count"]:
                        raise RuntimeError("文档仍有可检索记录")
            await _advance(runtime, doc_id, token, "storage")

        async def refresh_assets():
            current = await _snapshot(runtime, kb_id, doc_id)
            if current is None:
                raise KnowledgeError.from_code("KB_CONFLICT")
            return current

        async def delete_records(current):
            await _advance(runtime, doc_id, token, "records")
            async with runtime.database.async_session() as db:
                pages = await documents.delete_document_records(db, current, token=token)
            from .wiki.execution import publish_pages

            try:
                await asyncio.to_thread(publish_pages, runtime, kb_id, pages)
            except Exception:
                logger.exception("删除文档后 Wiki 页面通知失败 document_id=%s", doc_id)

        await documents.delete_document_resources(
            snapshot,
            redis=await runtime.redis.client(),
            dispatcher=TaskDispatcher(runtime=runtime),
            storage=KnowledgeFileStorage(runtime.storage),
            delete_search=delete_search,
            refresh_assets=refresh_assets,
            delete_records=delete_records,
        )
    except Exception as exc:
        delay = min(3600, 2 ** min(12, attempts + 1))
        async with runtime.database.async_session() as db, db.begin():
            await db.execute(
                update(ChunkCleanup)
                .where(*_owned(doc_id, token))
                .values(
                    attempts=attempts + 1,
                    error_type=type(exc).__name__[:128],
                    next_at=database_now() + timedelta(seconds=delay),
                    lease_token=None,
                    lease_expires_at=None,
                )
            )
        raise


def resume_deletions(runtime: ProcessRuntime) -> None:
    with runtime.database.sync_session() as db:
        docs = db.execute(
            select(ChunkCleanup.knowledge_id, ChunkCleanup.document_id)
            .where(*_due())
            .order_by(ChunkCleanup.updated_at, ChunkCleanup.document_id)
            .limit(10)
        ).all()
    for kb_id, doc_id in docs:
        try:
            runtime.run_async(lambda kb=kb_id, doc=doc_id: finish_deletion(runtime, kb, doc))
        except Exception:
            logger.exception("恢复文档删除失败 document_id=%s", doc_id)
