"""统一分块写入。PG 保存分块和待同步操作，ES 用于搜索。"""

from __future__ import annotations

import logging
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from datetime import timedelta
from itertools import batched
from typing import Any

from sqlalchemy import select

from ..application.runtime import ProcessRuntime
from ..errors import KnowledgeError
from ..errors.mapping import handle_chunk_embedding_length
from ..models.owned import ChunkWrite, Document, KnowledgeChunk
from ..rag.models.chunk import DocumentChunk
from ..rag.vdb.vector_store import (
    PreparedChunkBatch,
    TaskVectorStore,
    collection_name_for_knowledge,
)
from ..repositories import chunks as repository
from ..tasks.state import PARSE_CANCEL_KEY
from ..utils.datetime_utils import utcnow_naive
from .chunk_backfill import ensure_imported
from .document_mutation_guard import sync_document_mutation_guard

logger = logging.getLogger(__name__)
FINISHED = frozenset({"done", "rejected", "superseded"})


def writes_enabled(runtime: ProcessRuntime) -> bool:
    return getattr(runtime.settings, "kb_chunk_storage_mode", "legacy") != "legacy"


def reads_postgres(runtime: ProcessRuntime) -> bool:
    return getattr(runtime.settings, "kb_chunk_storage_mode", "legacy") == "postgres"


def operation(
    kb_id: uuid.UUID,
    doc_id: uuid.UUID,
    kind: str,
    chunks: list[DocumentChunk],
    *,
    operation_id: uuid.UUID | None = None,
    source_task_id: str | None = None,
    count: int = 0,
    meta_patch: dict[str, Any] | None = None,
) -> dict[str, Any]:
    items = [chunk.model_dump(mode="json", exclude={"children", "vector"}) for chunk in chunks]
    for item in items:
        repository.validate_metadata(item["metadata"])
    repository.validate_metadata(meta_patch)
    return {
        "id": str(operation_id or uuid.uuid4()),
        "knowledge_id": str(kb_id),
        "document_id": str(doc_id),
        "kind": kind,
        "chunks": items,
        "count": count,
        "meta_patch": meta_patch or {},
        "source_task_id": source_task_id,
    }


def write_task_batch(
    runtime: ProcessRuntime,
    kb_id: uuid.UUID,
    doc_id: uuid.UUID,
    task_id: str,
    chunks: list[DocumentChunk],
    *,
    replace: bool,
    count: int,
) -> list[str]:
    operation_id = uuid.uuid5(doc_id, f"parse:{task_id}" if replace else f"append:{task_id}")
    identities = {
        chunk.metadata["doc_id"]: uuid.uuid5(operation_id, str(i)).hex
        for i, chunk in enumerate(chunks)
    }
    for chunk in chunks:
        for field in ("doc_id", "parent_id", "source_chunk_id"):
            old_id = chunk.metadata.get(field)
            if old_id in identities:
                chunk.metadata[field] = identities[old_id]

    payload = operation(
        kb_id,
        doc_id,
        "replace" if replace else "add",
        chunks,
        operation_id=operation_id,
        source_task_id=task_id if replace else None,
        count=count,
    )
    return submit(runtime, payload, batch=True)["ids"]


def discard_task_chunks(
    runtime: ProcessRuntime,
    kb_id: uuid.UUID,
    doc_id: uuid.UUID,
    task_id: str,
    ids: list[str],
    *,
    replace: bool,
) -> None:
    if not ids:
        return
    with runtime.database.sync_session() as db:
        doc = db.get(Document, doc_id)
        if doc is None or doc.kb_id != kb_id:
            return
        if replace and doc.chunk_source_task_id not in (None, task_id):
            return
    submit(
        runtime,
        operation(
            kb_id,
            doc_id,
            "cancel",
            [DocumentChunk(page_content="", metadata={"doc_id": key}) for key in ids],
            operation_id=uuid.uuid5(doc_id, f"cancel:{task_id}"),
            source_task_id=task_id if replace else None,
        ),
        batch=False,
    )


def _finish_result(status: str, payload: dict[str, Any]) -> dict[str, Any]:
    if status == "done":
        return payload
    if status == "superseded":
        raise KnowledgeError.from_code("KB_CONFLICT", http_status_override=409)
    raise KnowledgeError.from_code(
        payload.get("error", "KB_SEARCH_UNAVAILABLE"),
        params=payload.get("error_params"),
        http_status_override=payload.get("http_status"),
    )


def submit(runtime: ProcessRuntime, payload: dict[str, Any], *, batch: bool) -> dict[str, Any]:
    op_id = uuid.UUID(payload["id"])
    kb_id, doc_id = uuid.UUID(payload["knowledge_id"]), uuid.UUID(payload["document_id"])
    if payload["kind"] != "replace":
        ensure_imported(runtime, kb_id, doc_id)
    with runtime.database.sync_session() as db, db.begin():
        repository.register(db, payload)
        job = db.get(ChunkWrite, op_id)
        status, saved = job.status, job.payload
    if status in FINISHED:
        return _finish_result(status, saved)
    if not batch or runtime.settings.kb_chunk_batch_transport == "direct":
        return execute(runtime, op_id)

    from ..tasks.chunk_writes import publish

    if status == "pending":
        publish(runtime.settings, op_id, doc_id)
    deadline = time.monotonic() + runtime.settings.kb_chunk_write_timeout_s
    while time.monotonic() < deadline:
        with runtime.database.sync_session() as db:
            job = db.get(ChunkWrite, op_id)
            if job is None:
                raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
            if job.status in FINISHED:
                return _finish_result(job.status, job.payload)
        time.sleep(0.1)
    raise KnowledgeError.from_code("KB_SEARCH_UNAVAILABLE", http_status_override=503)


def _vector_store(runtime: ProcessRuntime, doc_id: uuid.UUID):
    from .document_processing import _load_snapshot, build_task_chunk_index

    return build_task_chunk_index(runtime, _load_snapshot(runtime, doc_id, ""))


def _prepare(runtime: ProcessRuntime, doc_id: uuid.UUID, data: dict[str, Any]) -> list[dict]:
    if data["kind"] in {"delete", "cancel"} or not data["chunks"]:
        return []
    store = _vector_store(runtime, doc_id)
    chunks = [DocumentChunk.model_validate(item) for item in data["chunks"]]
    batches = list(batched(chunks, max(1, runtime.settings.embedding_batch_size)))
    with ThreadPoolExecutor(max_workers=max(1, runtime.settings.embedding_max_workers)) as pool:
        return [
            action
            for prepared in pool.map(store.prepare_chunks, batches)
            for action in prepared.actions
        ]


def _check_index_cleanup(response: Any, index: str, doc_id: uuid.UUID) -> None:
    if (
        response.get("failures")
        or response.get("timed_out")
        or response.get("_shards", {}).get("failed")
    ):
        raise RuntimeError(f"清理旧搜索索引失败 index={index} document_id={doc_id}")


def _delete_old_projections(
    client: Any,
    index: str,
    doc_id: uuid.UUID,
    targets: dict[str, tuple[int, bool]],
    retained: dict[str, list[str]],
    *,
    clear_legacy: bool,
    refresh: bool,
) -> None:
    if (not targets and not clear_legacy) or not client.indices.exists(index=index):
        return
    client.indices.refresh(index=index)
    if clear_legacy:
        # 整篇替换允许在旧索引已丢失或尚未回填时重建正文。
        legacy = client.delete_by_query(
            index=index,
            refresh=refresh,
            conflicts="abort",
            query={
                "bool": {
                    "filter": [{"term": {"metadata.document_id": str(doc_id)}}],
                    "must_not": [{"exists": {"field": "content_revision"}}],
                }
            },
        )
        _check_index_cleanup(legacy, index, doc_id)
    groups: dict[tuple[int, bool], list[str]] = {}
    for key, state in targets.items():
        groups.setdefault(state, []).append(key)
    for (revision, deleted), keys in groups.items():
        for window in batched(keys, 500):
            filters = [
                {"term": {"metadata.document_id": str(doc_id)}},
                {"terms": {"metadata.doc_id": list(window)}},
                {
                    "bool": {
                        "should": [
                            {"bool": {"must_not": [{"exists": {"field": "content_revision"}}]}},
                            {"range": {"content_revision": {"lte" if deleted else "lt": revision}}},
                        ],
                        "minimum_should_match": 1,
                    }
                },
            ]
            query: dict[str, Any] = {"filter": filters}
            preserve = [physical for key in window for physical in retained.get(key, ())]
            if preserve:
                query["must_not"] = [{"ids": {"values": preserve}}]
            response = client.delete_by_query(
                index=index,
                refresh=refresh,
                query={"bool": query},
                conflicts="abort",
            )
            _check_index_cleanup(response, index, doc_id)


def _project(
    runtime: ProcessRuntime,
    doc_id: uuid.UUID,
    data: dict[str, Any],
    guard: Any,
) -> dict[str, Any]:
    targets = data["targets"]
    with runtime.database.sync_session() as db:
        doc_status = db.scalar(select(Document.status).where(Document.id == doc_id))
        rows = db.scalars(
            select(KnowledgeChunk).where(
                KnowledgeChunk.document_id == doc_id, KnowledgeChunk.chunk_id.in_(targets)
            )
        )
        current = {
            row.chunk_id: (row.revision, row.deleted)
            for row in rows
            if row.revision == targets[row.chunk_id]
        }
    client = runtime.elasticsearch.sync_client()
    index = collection_name_for_knowledge(data["knowledge_id"])
    retained: dict[str, list[str]] = {}
    actions = []
    for action in data["actions"]:
        source = action["_source"]
        key = source.get("chunk_id") or source["metadata"]["doc_id"]
        if key not in current or current[key][1]:
            continue
        if source["metadata"].get("is_enabled", True):
            source["metadata"]["status"] = doc_status
        else:
            source["metadata"]["status"] = 0
        physical_id = action.get("_id") or uuid.uuid5(doc_id, key).hex
        retained.setdefault(key, []).append(physical_id)
        actions.append(
            {
                **action,
                "_id": physical_id,
                "_version": current[key][0] + 1,
                "_version_type": "external_gte",
            }
        )

    guard.ensure_owned()
    if actions:
        store = TaskVectorStore(
            client,
            data["knowledge_id"],
            None,
            structured_multimodal=any(action["_source"].get("unit_kind") for action in actions),
        )
        store.write_prepared_batches(
            [
                PreparedChunkBatch(actions=window, chunk_count=len(window))
                for window in batched(actions, 200)
            ]
        )
    _delete_old_projections(
        client,
        index,
        doc_id,
        current,
        retained,
        clear_legacy=data.get("clear_legacy", False),
        refresh=data.get("refresh", True),
    )
    guard.ensure_owned()
    return current


def execute(runtime: ProcessRuntime, op_id: uuid.UUID) -> dict[str, Any]:
    op_lock = uuid.uuid5(op_id, "chunk-write")
    redis = runtime.redis.sync_client()
    with sync_document_mutation_guard(redis, op_lock):
        with runtime.database.sync_session() as db:
            job = db.get(ChunkWrite, op_id)
            if job is None:
                raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
            status, data, doc_id = job.status, job.payload, job.document_id
        if status in FINISHED:
            return _finish_result(status, data)

        try:
            embedding_errors = (
                handle_chunk_embedding_length() if data.get("versioned_api") else nullcontext()
            )
            with embedding_errors:
                actions = _prepare(runtime, doc_id, data) if status == "pending" else []
            with sync_document_mutation_guard(redis, doc_id) as guard:
                with runtime.database.sync_session() as db, db.begin():
                    job = db.get(ChunkWrite, op_id, with_for_update=True)
                    doc = db.get(Document, doc_id, with_for_update=True)
                    if job is None or doc is None:
                        raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
                    if job.status == "pending":
                        source_task = data.get("source_task_id")
                        cancelled = redis.get(PARSE_CANCEL_KEY.format(doc_id=doc_id))
                        outdated = source_task is not None and doc.chunk_source_task_id not in (
                            None,
                            source_task,
                        )
                        if outdated or (
                            data["kind"] != "cancel"
                            and (cancelled or (source_task is not None and doc.run == 2))
                        ):
                            job.status, job.payload = "superseded", {}
                        else:
                            guard.ensure_owned()
                            repository.apply(db, job, doc, actions)
                    status, data = job.status, job.payload
                if status in FINISHED:
                    return _finish_result(status, data)
                revisions = _project(runtime, doc_id, data, guard)
                with runtime.database.sync_session() as db, db.begin():
                    for key, (revision, _) in revisions.items():
                        row = db.get(KnowledgeChunk, (doc_id, key))
                        if row is not None and row.revision == revision:
                            row.indexed_revision = revision
                    job = db.get(ChunkWrite, op_id, with_for_update=True)
                    saved = {"ids": data["ids"]}
                    job.status, job.payload, job.updated_at = "done", saved, utcnow_naive()
                    guard.ensure_owned()
                return saved
        except Exception as exc:
            if not isinstance(exc, KnowledgeError):
                logger.exception("写入分块失败 document_id=%s operation_id=%s", doc_id, op_id)
            with runtime.database.sync_session() as db, db.begin():
                job = db.get(ChunkWrite, op_id, with_for_update=True)
                if job is not None and job.status == "pending":
                    if isinstance(exc, KnowledgeError):
                        rejection = {
                            "error": exc.code,
                            "error_params": dict(exc.params),
                            "http_status": exc.http_status_override,
                        }
                    else:
                        rejection = {"error": "KB_SEARCH_UNAVAILABLE"}
                    job.status, job.payload = "rejected", rejection
                elif job is not None and job.status == "indexing":
                    retries = job.payload.get("retries", 0) + 1
                    job.payload = {**job.payload, "retries": retries}
                    delay = min(60, 2 ** min(retries, 6))
                    job.updated_at = utcnow_naive() + timedelta(seconds=delay)
            raise


def recover_one(runtime: ProcessRuntime) -> bool:
    with runtime.database.sync_session() as db:
        op_id = db.scalar(
            select(ChunkWrite.id)
            .where(
                ChunkWrite.status == "indexing",
                ChunkWrite.updated_at <= utcnow_naive(),
            )
            .order_by(ChunkWrite.updated_at)
            .limit(1)
        )
    if op_id is None:
        return False
    try:
        execute(runtime, op_id)
    except Exception:
        logger.exception("分块索引补偿失败 operation_id=%s", op_id)
    return True
