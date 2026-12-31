"""同文档同目标一次向量化和 Bulk。PG 登记位置、回执分属两个短事务。"""

import asyncio
import json
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import replace
from itertools import batched

from elasticsearch import ApiError, TransportError
from sqlalchemy import select

from ..application.runtime import ProcessRuntime
from ..errors.mapping import (
    handle_chunk_embedding_length,
    model_admission_denied,
    model_progress_reason,
)
from ..integrations.model.errors import ModelInvokeFailedError
from ..models.owned import Chunk, Document
from ..processing.links import record_index_receipts
from ..processing.state import index_receipts
from ..processing.telemetry import index_write, note
from ..rag.vdb.snapshot import iter_snapshot, require_complete
from ..repositories.chunks import (
    Claim,
    apply_receipt,
    database_now,
    document_for_update,
    lock_projection_source,
    record_slots,
    settle_count,
)
from .chunk_batches import complete_batch, note_index_retry
from .chunk_indexing import (
    MANAGED_ID_PREFIXES,
    ProjectionError,
    _desired_slots,
    _ensure_index,
    _operations,
    _resolve_profile,
    _scope,
    profile_key,
)


def profiles_for_document(runtime, claims, *, target=None, api_loop=None):
    """调用方按文档分组，目标模型由同一份配置解析，保留每块的文件资产和元数据。"""
    first = next((c for c in claims if not c.deleted and not c.data.reference_only), claims[0])
    profile = _resolve_profile(runtime, first, target=target, api_loop=api_loop)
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
        profiles[c.data.chunk_id].chunk
        for c in claims if not c.deleted and not c.data.reference_only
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
    with index_write(len(owners)) as write:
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
        if write and errors:
            write.record(
                result="partial_failure" if len(errors) < len(valid) else "failure",
                code="KB_INDEX_WRITE_FAILED", outputs={"失败数": len(errors)},
            )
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


def _retire_legacy(client, index, first, keys, errors):
    if not keys or not client.indices.exists(index=index):
        return
    hits = iter_snapshot(client, index, query=_scope(first, sorted(keys)))
    old = (hit for hit in hits if not hit["_id"].startswith(MANAGED_ID_PREFIXES))
    for page in batched(old, 500):
        deletes = []
        owners = []
        for hit in page:
            source = hit["_source"]
            key = source.get("chunk_id") or source["metadata"]["doc_id"]
            if key not in keys:
                raise ProjectionError("历史单元归属已变化")
            owners.append(key)
            deletes.append({"delete": {
                "_index": index, "_id": hit["_id"],
                "if_seq_no": hit["_seq_no"], "if_primary_term": hit["_primary_term"],
            }})
        results = client.bulk(operations=deletes, refresh="wait_for")["items"]
        if len(results) != len(owners):
            raise ProjectionError("历史单元撤下回执不完整")
        for key, item in zip(owners, results, strict=True):
            result = item["delete"]
            if result["status"] == 404 and not result.get("error"):
                continue
            if result["status"] != 200 or result.get("error"):
                errors[key] = f"legacy_delete {result['status']}"
            elif (result.get("_shards") or {}).get("failed"):
                errors[key] = "legacy_delete_incomplete"


def project_group(
    runtime: ProcessRuntime,
    claims: Sequence[Claim],
    *,
    api_loop: asyncio.AbstractEventLoop | None = None,
) -> bool:
    """按文档分批写入，返回整组是否确认。旧版请求须整组确认，后台可逐条重试。"""
    first = claims[0]
    profiles = profiles_for_document(runtime, claims, api_loop=api_loop)
    if not profiles:
        return False
    reserved = []
    legacy = set()
    with runtime.database.sync_session() as db, db.begin():
        if not lock_projection_source(db, first.knowledge_id, first.document_id):
            return False
        for row, claim, _ in _owned_rows(db, claims):
            profile = profiles[row.chunk_id]
            item = record_slots(row, claim, _desired_slots(claim, profile),
                                profile_key(profile, claim))
            if item is not None:
                reserved.append(item)
                if row.batch_id is None and row.revision > 0:
                    legacy.add(row.chunk_id)
    if not reserved or (api_loop is not None and len(reserved) != len(claims)):
        return False

    def valid_keys():
        with runtime.database.sync_session() as db:
            if not lock_projection_source(db, first.knowledge_id, first.document_id):
                return set()
            return {row.chunk_id for row, _, _ in _owned_rows(db, reserved)}

    terminal = False
    try:
        ops, vector = prepare_operations(reserved, profiles)
    except ModelInvokeFailedError as exc:
        # 旧版请求由调用方整批撤回。后台准入被拒时直接结束本批，避免拆成单块重发。
        if api_loop is not None or not model_admission_denied(exc):
            raise
        terminal = True
        note(exc=exc)
        detail = json.dumps({"model_message": model_progress_reason(exc)}, ensure_ascii=False)
        errors = {c.data.chunk_id: detail for c in reserved}
    else:
        try:
            group = profiles[first.data.chunk_id]
            errors = write_operations(runtime, group, ops, vector, valid_keys)
            if legacy:
                keys = legacy.intersection(valid_keys()).difference(errors)
                _retire_legacy(
                    runtime.elasticsearch.sync_client(), group.index, first, keys, errors
                )
        except (ApiError, TransportError, RuntimeError) as exc:
            note(exc=exc)
            # 成批断网不能触发同一轮按条重发。保留版本与位置，下轮整批幂等重试。
            errors = {c.data.chunk_id: type(exc).__name__ for c in reserved}
    # 旧版新增按整批确认。部分失败由请求方撤回，不能先结算成功的子集。
    if api_loop is not None and errors:
        raise ProjectionError("批量分块索引写入失败")
    with runtime.database.sync_session() as db, db.begin():
        doc = document_for_update(db, first.document_id, first.knowledge_id)
        if doc is None or doc.chunks_delete_requested_at is not None:
            return False
        owned = list(_owned_rows(db, reserved))
        if api_loop is not None and len(owned) != len(claims):
            return False
        for row, claim, now in owned:
            error = errors.get(row.chunk_id)
            budget = claim.attempts if terminal else runtime.settings.kb_chunk_es_max_attempts
            apply_receipt(row, claim, error, budget, now)
            if error:
                note_index_retry(doc, row)
            else:
                settle_count(doc, row)
        db.flush()
        index_receipts(db, doc, (row for row, _, _ in owned))
        complete_batch(db, doc)
        statuses = [row.index_status for row, _, _ in owned]
    record_index_receipts(statuses)
    return not errors and len(owned) == len(claims)
