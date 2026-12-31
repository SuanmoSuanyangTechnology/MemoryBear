"""Reconcile document recall status from the database after interrupted ES writes."""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from uuid import UUID, uuid4

from redis.exceptions import RedisError
from sqlalchemy import select

from ..application.runtime import ProcessRuntime
from ..errors import KnowledgeError
from ..models.owned import ChunkIndexBuild, Document, Knowledge
from ..rag.vdb.snapshot import _VECTOR_SCRIPT, require_complete
from .document_mutation_guard import (
    AsyncDocumentMutationGuard,
    DocumentMutationLeaseLost,
    async_document_mutation_guard,
)
from .qa_export import collection_name_for_knowledge

logger = logging.getLogger(__name__)
_PENDING = "kb:document_status:pending"
_RECHECK_SECONDS = 60
_PAGE_SIZE = 200


async def _indexes(runtime: ProcessRuntime, kb_id: UUID) -> set[str]:
    async with runtime.database.async_session() as db:
        row = (await db.execute(
            select(
                Knowledge.chunk_index_name, ChunkIndexBuild.source_index,
                ChunkIndexBuild.target_index,
            )
            .outerjoin(ChunkIndexBuild, ChunkIndexBuild.knowledge_id == Knowledge.id)
            .where(Knowledge.id == kb_id)
        )).first()
    indexes = {collection_name_for_knowledge(kb_id)}
    if row is not None:
        indexes.update(value for value in row if value)
    return indexes


def _status_operations(hits: list[dict], status: int) -> list[dict]:
    operations = []
    for hit in hits:
        source = hit["_source"]
        metadata = source["metadata"]
        enabled = metadata.get("is_enabled")
        metadata["status"] = int(status == 1 and enabled is not False)
        vector = hit.get("fields", {}).get("vector")
        if vector and vector[0] is not None:
            source["vector"] = vector[0]
        action = {"_index": hit["_index"], "_id": hit["_id"]}
        if source.get("content_revision") is not None:
            # 沿用读取版本，较新的内容和删除标记会拒绝这次写入。
            action.update(version=hit["_version"], version_type="external_gte")
        else:
            action.update(if_seq_no=hit["_seq_no"], if_primary_term=hit["_primary_term"])
        operations.extend(({"index": action}, source))
    return operations


@dataclass
class StatusRepair:
    kb_id: UUID
    document_id: UUID
    indexes: set[str]
    member: str
    recheck: bool = False

    @classmethod
    async def register(
        cls, runtime: ProcessRuntime, kb_id: UUID, document_id: UUID,
    ) -> StatusRepair:
        indexes = await _indexes(runtime, kb_id)
        # 每次操作独立登记。旧请求及其重试只能删除自己的记录。
        member = json.dumps([str(kb_id), str(document_id), sorted(indexes), str(uuid4())])
        redis = await runtime.redis.client()
        await redis.zadd(_PENDING, {member: time.time() + _RECHECK_SECONDS})
        return cls(kb_id, document_id, indexes, member)

    async def _write(
        self, runtime: ProcessRuntime, guard: AsyncDocumentMutationGuard, index: str, status: int,
    ) -> None:
        client = await runtime.elasticsearch.client()
        if not await client.indices.exists(index=index):
            return
        # update_by_query 会递增 _version，导致后续按内容修订号写入的分块和删除标记冲突。
        page = await client.search(
            index=index, scroll="2m", sort=["_doc"], size=_PAGE_SIZE, version=True,
            seq_no_primary_term=True, allow_partial_search_results=False, source=True,
            query={"bool": {
                "filter": [{"term": {"metadata.document_id": str(self.document_id)}}],
                "must_not": [{"term": {"projection_deleted": True}}],
            }},
            # 部分历史索引从 _source 排除了向量，整条写回时必须保留它。
            script_fields={"vector": {"script": {"source": (
                "if (!doc.containsKey('vector') || params._source.containsKey('vector')) "
                "{ return null; } " + _VECTOR_SCRIPT
            )}}},
        )
        cursor = page.get("_scroll_id")
        try:
            while True:
                require_complete(page, "document_status")
                hits = page["hits"]["hits"]
                if not hits:
                    break
                operations = _status_operations(hits, status)
                await guard.ensure_owned()
                result = await client.bulk(operations=operations, refresh=True)
                items = result["items"]
                if result.get("errors") or len(items) != len(hits):
                    raise KnowledgeError.from_code(
                        "KB_SEARCH_UNAVAILABLE", http_status_override=503,
                    )
                for item in items:
                    value = item["index"]
                    require_complete(value, "document_status")
                    if value.get("error") or value["status"] not in (200, 201):
                        raise KnowledgeError.from_code(
                            "KB_SEARCH_UNAVAILABLE", http_status_override=503,
                        )
                if not cursor or len(hits) < _PAGE_SIZE:
                    break
                page = await client.scroll(scroll_id=cursor, scroll="2m")
                cursor = page.get("_scroll_id", cursor)
        finally:
            if cursor:
                await client.clear_scroll(scroll_id=cursor)

    async def write(
        self, runtime: ProcessRuntime, guard: AsyncDocumentMutationGuard, status: int,
        *, repairing: bool = False,
    ) -> bool:
        complete = True
        for index in sorted(self.indexes):
            try:
                await self._write(runtime, guard, index, status)
            except DocumentMutationLeaseLost:
                raise
            except Exception as exc:
                if not repairing:
                    if isinstance(exc, KnowledgeError):
                        raise
                    # 传输中断时客户端无法确定 ES 端的任务是否已经结束。
                    self.recheck = True
                    raise KnowledgeError.from_code(
                        "KB_SEARCH_UNAVAILABLE", http_status_override=503,
                    ) from exc
                logger.exception("Document status repair failed document=%s index=%s",
                                 self.document_id, index)
                complete = False
        return complete

    async def complete(self, runtime: ProcessRuntime) -> None:
        try:
            redis = await runtime.redis.client()
            await redis.zrem(_PENDING, self.member)
        except RedisError:
            # 已提交的操作不因清理标记失败而回滚，后台将按最新 DB 状态重放。
            logger.exception("Failed to clear document status repair document=%s", self.document_id)

    async def restore(self, runtime: ProcessRuntime) -> None:
        try:
            redis = await runtime.redis.client()
            async with async_document_mutation_guard(redis, self.document_id, wait=0) as guard:
                if await redis.zscore(_PENDING, self.member) is None:
                    return
                async with runtime.database.async_session() as db:
                    status = await db.scalar(select(Document.status).where(
                        Document.id == self.document_id, Document.kb_id == self.kb_id,
                        Document.chunks_delete_requested_at.is_(None),
                    ))
                if status is not None:
                    self.indexes.update(await _indexes(runtime, self.kb_id))
                    if not await self.write(runtime, guard, status, repairing=True):
                        return
                    await guard.ensure_owned()
                if self.recheck and status is not None:
                    await redis.zadd(
                        _PENDING, {self.member: time.time() + _RECHECK_SECONDS}, xx=True,
                    )
                else:
                    await self.complete(runtime)
        except (TimeoutError, DocumentMutationLeaseLost):
            logger.warning("Document status repair lease unavailable document=%s", self.document_id)
        except Exception:
            logger.exception("Document status repair pending document=%s", self.document_id)


async def retry_status_repairs(runtime: ProcessRuntime) -> None:
    redis = await runtime.redis.client()
    due = await redis.zrangebyscore(_PENDING, "-inf", time.time(), start=0, num=8)
    for member in due:
        # 失败或进程退出后仍可重试。XX 防止已经完成的记录被重新创建。
        await redis.zadd(_PENDING, {member: time.time() + _RECHECK_SECONDS}, xx=True)
        kb, doc, indexes, _ = json.loads(member)
        await StatusRepair(UUID(kb), UUID(doc), set(indexes), member).restore(runtime)


def resume_status_repairs(runtime: ProcessRuntime) -> None:
    runtime.run_async(lambda: retry_status_repairs(runtime))
