"""同文档同目标一次向量化和 Bulk。PG 登记位置、回执分属两个短事务。"""

from collections import defaultdict
from dataclasses import replace

from elasticsearch import ApiError, TransportError
from sqlalchemy import select

from ..errors.mapping import handle_chunk_embedding_length
from ..models.owned import Chunk, Document
from ..rag.vdb.snapshot import require_complete
from ..repositories.chunks import (
    apply_receipt,
    database_now,
    document_for_update,
    lock_projection_source,
    record_slots,
    settle_count,
)
from .chunk_batches import complete_batch
from .chunk_indexing import (
    ProjectionError,
    _desired_slots,
    _ensure_index,
    _operations,
    _resolve_profile,
)


def profiles_for_document(runtime, claims, *, target=None):
    """调用方按文档分组，目标模型由同一份配置解析，保留每块的文件资产和元数据。"""
    first = next((c for c in claims if not c.deleted and not c.data.pg_only), claims[0])
    profile = _resolve_profile(runtime, first, target=target)
    with runtime.database.sync_session() as db:
        doc = db.get(Document, first.document_id)
        if doc is None or doc.chunks_delete_requested_at is not None:
            return {}
        return {
            c.data.chunk_id: replace(profile, chunk=c.data.as_document_chunk(doc)) for c in claims
        }


def prepare_operations(claims, profiles):
    profile = profiles[claims[0].data.chunk_id]
    chunks = [
        profiles[c.data.chunk_id].chunk for c in claims if not c.deleted and not c.data.pg_only
    ]
    grouped = defaultdict(list)
    if chunks:
        with handle_chunk_embedding_length():
            prepared = profile.store.prepare_chunks(chunks)
        for action in prepared.actions:
            source = action["_source"]
            grouped[source["metadata"]["doc_id"]].append(action)
    operations = {}
    vector = None
    for claim in claims:
        key = claim.data.chunk_id
        current = profiles[key]
        operations[key], sample = _operations(
            claim, _desired_slots(claim, current), current, current.index, grouped[key]
        )
        vector = vector or sample
    return operations, vector


def write_operations(runtime, profile, operations, sample, valid_keys):
    """建好正确维度的映射后再核对租约。首批慢请求遇到文档删除时不会留下迟到写。"""
    client = runtime.elasticsearch.sync_client()
    index = profile.index
    if not any(operations.values()):
        return {}
    live = any(not source["projection_deleted"] for ops in operations.values()
               for source in ops[1::2])
    _ensure_index(client, profile, index, sample, desired=live)
    if not live and not client.indices.exists(index=index):
        return {}
    valid = valid_keys()
    owners, payload = [], []
    for key, ops in operations.items():
        if key in valid:
            owners.extend([key] * (len(ops) // 2))
            payload.extend(ops)
    if not payload:
        return {}
    items = client.bulk(operations=payload, refresh="wait_for")["items"]
    if len(items) != len(owners):
        raise ProjectionError("ES Bulk 回执条数不一致")
    errors = {}
    for key, item in zip(owners, items, strict=True):
        result = item["index"]
        try:
            require_complete(result, "chunk_bulk")
        except RuntimeError:
            errors[key] = "incomplete_shards"
        if not 200 <= result["status"] < 300 or result.get("error"):
            reason = (result.get("error") or {}).get("type", "unknown")
            errors[key] = f"bulk {result['status']} {reason}"[:256]
    return errors


def _owned_rows(db, claims):
    by_key = {c.data.chunk_id: c for c in claims}
    rows = db.scalars(
        select(Chunk).where(
            Chunk.document_id == claims[0].document_id,
            Chunk.chunk_id.in_(by_key),
            Chunk.index_status == "indexing",
        ).order_by(Chunk.chunk_id).with_for_update()
    ).all()
    now = db.scalar(select(database_now()))
    for row in rows:
        c = by_key[row.chunk_id]
        if (c.revision == row.revision and c.token == row.lease_token
                and row.lease_expires_at > now):
            yield row, c, now


def project_new_chunks(runtime, claims):
    """新建分块可批量幂等重试。历史副本撤下、末次超时走逐条核对。"""
    first = claims[0]
    profiles = profiles_for_document(runtime, claims)
    if not profiles:
        return None
    reserved = []
    with runtime.database.sync_session() as db, db.begin():
        if not lock_projection_source(db, first.knowledge_id, first.document_id):
            return None
        for row, claim, _ in _owned_rows(db, claims):
            profile = profiles[row.chunk_id]
            if item := record_slots(row, claim, _desired_slots(claim, profile), profile.key):
                reserved.append(item)
    if not reserved:
        return None

    def valid_keys():
        with runtime.database.sync_session() as db:
            if not lock_projection_source(db, first.knowledge_id, first.document_id):
                return set()
            return {row.chunk_id for row, _, _ in _owned_rows(db, reserved)}

    ops, vector = prepare_operations(reserved, profiles)
    try:
        errors = write_operations(runtime, profiles[first.data.chunk_id], ops, vector, valid_keys)
    except (ApiError, TransportError, ProjectionError) as exc:
        # 成批断网不能触发同一轮按条重发。保留版本与位置，下轮整批幂等重试。
        errors = {c.data.chunk_id: type(exc).__name__ for c in reserved}
    manual = False
    with runtime.database.sync_session() as db, db.begin():
        doc = document_for_update(db, first.document_id, first.knowledge_id)
        if doc is None or doc.chunks_delete_requested_at is not None:
            return None
        for row, claim, now in _owned_rows(db, reserved):
            error = errors.get(row.chunk_id)
            apply_receipt(row, claim, error, runtime.settings.kb_chunk_es_max_attempts, now)
            if not error and (row.batch_id is None or row.batch_id != doc.active_batch_id):
                settle_count(doc, row)
                manual = True
        db.flush()
        complete_batch(db, doc)
        if manual and doc.run == 0 and doc.progress == 1:
            return first.knowledge_id, first.document_id
    return None
