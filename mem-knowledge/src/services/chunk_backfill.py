"""按文档迁移同一环境的历史 ES 分块，支持重复回填与对账。"""

from __future__ import annotations

import argparse
import json
import logging
import sys
import uuid
from collections.abc import Iterator
from typing import Any, Literal

from sqlalchemy import func, select

from ..application.runtime import ProcessRuntime, get_worker_runtime
from ..errors import KnowledgeError
from ..models.owned import ChunkWrite, Document, Knowledge, KnowledgeChunk
from ..rag.vdb.legacy_records import logical_record, stream_records
from ..rag.vdb.vector_store import collection_name_for_knowledge
from ..repositories.chunks import select_chunks, validate_metadata
from ..utils.datetime_utils import utcnow_naive
from .document_mutation_guard import sync_document_mutation_guard

logger = logging.getLogger(__name__)
LegacyChunk = tuple[str, dict[str, Any], list[float] | None]


def _records(client: Any, kb_id: uuid.UUID, doc_id: uuid.UUID) -> dict[str, LegacyChunk]:
    index = collection_name_for_knowledge(kb_id)
    records: dict[str, LegacyChunk] = {}
    if client.indices.exists(index=index):
        client.indices.refresh(index=index)
    query = {"term": {"metadata.document_id": str(doc_id)}}
    for _, source in stream_records(client, index, query):
        logical = logical_record(source)
        if logical is None:
            continue
        key, value = logical
        body, meta, _ = value
        if (
            meta.get("knowledge_id") != str(kb_id)
            or meta.get("document_id") != str(doc_id)
            or not isinstance(body, str)
            or len(key) > 256
        ):
            raise ValueError(f"历史分块归属或正文无效 chunk_id={key}")
        validate_metadata(meta)
        if key in records and records[key] != value:
            raise ValueError(f"存在正文或向量冲突的历史分块 chunk_id={key}")
        records[key] = value
    return records


def inspect_document(
    runtime: ProcessRuntime,
    kb_id: uuid.UUID,
    doc_id: uuid.UUID,
    *,
    mode: Literal["plan", "apply", "verify"],
) -> dict[str, Any]:
    redis = runtime.redis.sync_client()
    with sync_document_mutation_guard(redis, doc_id) as guard:
        with runtime.database.sync_session() as db:
            doc = db.execute(
                select(Document.chunks_initialized, Document.chunk_num).where(
                    Document.id == doc_id, Document.kb_id == kb_id
                )
            ).one_or_none()
        if doc is None:
            raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
        if mode == "apply" and doc.chunks_initialized:
            return {"initialized": True, "inserted": 0}
        source = _records(runtime.elasticsearch.sync_client(), kb_id, doc_id)
        if doc.chunk_num and not source:
            raise ValueError("历史文档的分块计数为正，ES 中缺少正文")
        if mode == "plan":
            return {"initialized": doc.chunks_initialized, "source": len(source)}
        if mode == "verify":
            with runtime.database.sync_session() as db:
                rows = {
                    row.chunk_id: (row.content, row.meta, row.vector)
                    for row in db.scalars(select_chunks(kb_id, doc_id))
                }
                pending = db.scalar(
                    select(func.count())
                    .select_from(ChunkWrite)
                    .where(
                        ChunkWrite.document_id == doc_id,
                        ChunkWrite.status.in_(("pending", "indexing")),
                    )
                )
            return {
                "initialized": doc.chunks_initialized,
                "source": len(source),
                "pg": len(rows),
                "pending_writes": pending,
                "missing": sorted(source.keys() - rows.keys()),
                "extra": sorted(rows.keys() - source.keys()),
                "different": sorted(
                    key for key in source.keys() & rows.keys() if source[key] != rows[key]
                ),
            }

        if mode != "apply":
            raise ValueError(f"不支持的分块迁移模式 {mode!r}")
        guard.ensure_owned()
        with runtime.database.sync_session() as db, db.begin():
            document = db.get(Document, doc_id, with_for_update=True)
            if document is None or document.kb_id != kb_id:
                raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
            if document.chunks_initialized:
                return {"initialized": True, "inserted": 0}
            inserted = 0
            for key, (body, meta, vector) in source.items():
                if db.get(KnowledgeChunk, (doc_id, key)) is not None:
                    continue
                db.add(
                    KnowledgeChunk(
                        document_id=doc_id,
                        chunk_id=key,
                        knowledge_id=kb_id,
                        sort_id=meta.get("sort_id") or 0,
                        content=body,
                        meta=meta,
                        vector=vector,
                        revision=0,
                        indexed_revision=0,
                        deleted=False,
                        updated_at=utcnow_naive(),
                    )
                )
                inserted += 1
            document.chunks_initialized = True
            guard.ensure_owned()
        return {"initialized": True, "source": len(source), "inserted": inserted}


def ensure_imported(runtime: ProcessRuntime, kb_id: uuid.UUID, doc_id: uuid.UUID) -> None:
    with runtime.database.sync_session() as db:
        ready = db.scalar(
            select(Document.chunks_initialized).where(
                Document.id == doc_id, Document.kb_id == kb_id
            )
        )
    if ready is None:
        raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
    if not ready:
        inspect_document(runtime, kb_id, doc_id, mode="apply")


def _documents(runtime: ProcessRuntime, kb_id: uuid.UUID | None) -> Iterator[tuple]:
    cursor = None
    while True:
        stmt = select(Document.kb_id, Document.id).join(Knowledge, Knowledge.id == Document.kb_id)
        if kb_id is not None:
            stmt = stmt.where(Document.kb_id == kb_id)
        if cursor is not None:
            stmt = stmt.where(Document.id > cursor)
        with runtime.database.sync_session() as db:
            page = db.execute(stmt.order_by(Document.id).limit(200)).all()
        if not page:
            return
        yield from page
        cursor = page[-1].id


def _orphaned_records(
    runtime: ProcessRuntime,
    kb_id: uuid.UUID,
) -> Iterator[dict[str, Any]]:
    client = runtime.elasticsearch.sync_client()
    index = collection_name_for_knowledge(kb_id)
    if not client.indices.exists(index=index):
        return
    composite: dict[str, Any] = {
        "size": 500,
        "sources": [
            {
                "document_id": {
                    "terms": {
                        "field": "metadata.document_id",
                        "missing_bucket": True,
                    }
                }
            }
        ],
    }
    while True:
        response = client.search(
            index=index,
            size=0,
            allow_partial_search_results=False,
            aggs={"documents": {"composite": composite}},
        )
        if response.get("timed_out") or response.get("_shards", {}).get("failed"):
            raise RuntimeError(f"无法完整核对历史分块归属 index={index}")
        result = response["aggregations"]["documents"]
        ids = {}
        for bucket in result["buckets"]:
            value = bucket["key"]["document_id"]
            if value:
                try:
                    ids[value] = uuid.UUID(value)
                except ValueError:
                    pass
        with runtime.database.sync_session() as db:
            known = set(
                db.scalars(
                    select(Document.id).where(
                        Document.kb_id == kb_id,
                        Document.id.in_(ids.values()),
                    )
                )
            )
        for bucket in result["buckets"]:
            value = bucket["key"]["document_id"]
            if ids.get(value) not in known:
                yield {
                    "knowledge_id": str(kb_id),
                    "orphan_document_id": value,
                    "es_records": bucket["doc_count"],
                }
        after = result.get("after_key")
        if not result["buckets"] or not after:
            return
        if composite.get("after") == after:
            raise RuntimeError(f"历史归属核对游标未推进 index={index}")
        composite["after"] = after


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("mode", choices=("plan", "apply", "verify"))
    scope = parser.add_mutually_exclusive_group(required=True)
    scope.add_argument("--knowledge-id", type=uuid.UUID)
    scope.add_argument("--all", action="store_true")
    args = parser.parse_args()
    runtime = get_worker_runtime()
    if args.mode == "apply" and runtime.settings.kb_chunk_storage_mode == "legacy":
        parser.error("回填前须先启用双写，防止旧写入链路造成已回填数据失效")
    failed = False
    try:
        for kb_id, doc_id in _documents(runtime, args.knowledge_id):
            try:
                result = inspect_document(runtime, kb_id, doc_id, mode=args.mode)
                if args.mode == "verify":
                    failed |= not result["initialized"] or any(
                        result[key] for key in ("missing", "extra", "different", "pending_writes")
                    )
            except Exception as exc:
                logger.exception("分块迁移失败 knowledge_id=%s document_id=%s", kb_id, doc_id)
                result = {"error_type": type(exc).__name__, "error": str(exc)}
                failed = True
            print(
                json.dumps(
                    {"knowledge_id": str(kb_id), "document_id": str(doc_id), **result},
                    ensure_ascii=False,
                ),
                flush=True,
            )
        if args.mode != "apply":
            with runtime.database.sync_session() as db:
                kb_stmt = select(Knowledge.id).where(Knowledge.type != "Folder")
                if args.knowledge_id is not None:
                    kb_stmt = kb_stmt.where(Knowledge.id == args.knowledge_id)
                scope_ids = db.scalars(kb_stmt).all()
            for kb_id in scope_ids:
                try:
                    for record in _orphaned_records(runtime, kb_id):
                        print(json.dumps(record, ensure_ascii=False), flush=True)
                        failed |= args.mode == "verify"
                except Exception:
                    logger.exception("历史分块归属核对失败 knowledge_id=%s", kb_id)
                    failed = True
    finally:
        runtime.close_sync()
    return int(failed)


if __name__ == "__main__":
    sys.exit(main())
