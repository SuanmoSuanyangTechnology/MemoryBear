"""把 PostgreSQL 的逻辑分块投影到 Elasticsearch。"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import uuid
from dataclasses import dataclass
from typing import Any

from elasticsearch import BadRequestError
from redbear_model import QWEN3_VL_EMBEDDING_DIMENSION
from sqlalchemy import select

from ..application.runtime import ProcessRuntime
from ..errors import KnowledgeError
from ..errors.mapping import (
    handle_chunk_embedding_length,
    model_admission_denied,
    model_progress_reason,
)
from ..integrations.model.embedding import RedBearEmbeddings
from ..integrations.model.invoke_backend import ref_from_view
from ..integrations.model.views import is_qwen3_vl_embedding_view
from ..models.owned import Chunk, Document, Knowledge
from ..models.references import Workspace
from ..processing.links import record_index_receipts
from ..processing.state import index_receipts
from ..processing.telemetry import index_write, note
from ..rag.models.chunk import DocumentChunk
from ..rag.models.retrieval_unit import build_retrieval_units
from ..rag.models.task_runtime import TaskModelFactory
from ..rag.vdb.snapshot import iter_snapshot, require_complete
from ..rag.vdb.vector_store import TaskVectorStore, collection_name_for_knowledge
from ..repositories.chunks import (
    Claim,
    claim_chunks,
    claim_matches,
    document_for_update,
    reserve_slots,
    settle_count,
    write_receipt,
)
from ..repositories.parser_configuration import knowledge_configuration
from .chunk_batches import complete_batch, note_index_retry
from .multimodal_image import StorageImageResolver

logger = logging.getLogger(__name__)
PLAIN_SLOT = "plain"
MANAGED_ID_PREFIXES = ("pg1:p:", "pg1:u:")
DELETE_MARKER = "projection_deleted"


class ProjectionError(RuntimeError):
    pass


def physical_id(doc_id: uuid.UUID, chunk_id: str, slot: str) -> str:
    if slot == PLAIN_SLOT:
        return f"pg1:p:{uuid.uuid5(doc_id, chunk_id).hex}"
    kind, position = slot.split(":")
    identity = json.dumps(
        [chunk_id, kind, int(position)], ensure_ascii=False, separators=(",", ":")
    )
    return f"pg1:u:{uuid.uuid5(doc_id, identity).hex}"


@dataclass(frozen=True)
class IndexProfile:
    chunk: DocumentChunk
    store: TaskVectorStore
    multimodal: bool
    key: str
    index: str | None = None


def _resolve_profile(
    runtime: ProcessRuntime, claim: Claim, *, api_loop: asyncio.AbstractEventLoop | None = None,
    target: tuple[uuid.UUID, str] | None = None,
) -> IndexProfile:
    with runtime.database.sync_session() as db:
        document = db.get(Document, claim.document_id)
        knowledge = db.get(Knowledge, claim.knowledge_id, with_for_update={"read": True})
        if (document is None or knowledge is None or document.kb_id != knowledge.id
                or document.chunks_delete_requested_at is not None):
            raise ProjectionError("分块所属文档或知识库已变化")
        chunk = claim.data.as_document_chunk(document)
        index_strategy = knowledge_configuration(knowledge).index_strategy
        need_model = index_strategy in {"rag", "rag_wiki"} and not (
            claim.deleted or claim.data.reference_only
        )
        configured_model, index = target or (
            knowledge.embedding_id,
            knowledge.chunk_index_name or collection_name_for_knowledge(knowledge.id),
        )
        workspace = db.get(Workspace, knowledge.workspace_id) if need_model else None
        tenant_id = workspace.tenant_id if workspace is not None else None
    embeddings = None
    multimodal = False
    facts: dict[str, Any] = {
        "index_strategy": index_strategy,
        "index": index,
        "file": {
            field: chunk.metadata[field] for field in ("file_id", "file_name", "file_created_at")
        },
    }
    if need_model:
        if configured_model is None or tenant_id is None:
            raise ProjectionError("缺少嵌入模型或租户")
        config = TaskModelFactory(runtime).resolve_embedding(configured_model, tenant_id)
        multimodal = is_qwen3_vl_embedding_view(config)
        facts.update(
            model_id=str(config.model_config_id),
            name=config.name,
            provider=str(config.provider),
            profile=config.profile.model_dump(mode="json"),
            strategy=config.load_balance_strategy,
            model_members=config.config.get("members"),
        )
        embeddings = RedBearEmbeddings.for_invoke_ref(
            ref_from_view(config, tenant_id),
            pool=runtime.model_runtime,
            multimodal=multimodal,
        )
    return IndexProfile(
        chunk,
        TaskVectorStore(
            runtime.elasticsearch.sync_client(),
            claim.knowledge_id,
            embeddings,
            index_name=index,
            vectorize=need_model,
            structured_multimodal=multimodal,
            image_resolver=StorageImageResolver(runtime, claim.knowledge_id, api_loop=api_loop)
            if multimodal
            else None,
            embedding_dimension=QWEN3_VL_EMBEDDING_DIMENSION if multimodal else None,
        ),
        multimodal,
        hashlib.sha256(json.dumps(facts, sort_keys=True).encode()).hexdigest(),
        index,
    )


def profile_key(profile: IndexProfile, claim: Claim) -> str:
    # 资产顺序决定图片单元的位置。同一批次共用模型配置，逐块补入自身有序资产。
    if not claim.data.asset_file_ids:
        return profile.key
    encoded = json.dumps([profile.key, claim.data.asset_file_ids]).encode()
    return hashlib.sha256(encoded).hexdigest()


def _desired_slots(claim: Claim, profile: IndexProfile) -> set[str]:
    if claim.deleted:
        return set()
    if claim.data.reference_only or not profile.multimodal:
        return {PLAIN_SLOT}
    return {f"{unit.kind}:{unit.unit_index}" for unit in build_retrieval_units(profile.chunk)}


def _scope(claim: Claim, keys: list[str] | None = None) -> dict:
    keys = keys or [claim.data.chunk_id]
    return {
        "bool": {
            "filter": [
                {"term": {"metadata.document_id": str(claim.document_id)}},
                {"term": {"metadata.knowledge_id": str(claim.knowledge_id)}},
                {
                    "bool": {
                        "should": [
                            {"terms": {"metadata.doc_id": keys}},
                            {"terms": {"chunk_id": keys}},
                        ],
                        "minimum_should_match": 1,
                    }
                },
            ],
        }
    }


def _checked_bulk(client: Any, operations: list[dict], *, deleting: bool = False) -> None:
    if not operations:
        return
    with index_write(0 if deleting else len(operations) // 2):
        response = client.bulk(operations=operations, refresh="wait_for")
        expected = len(operations) if deleting else len(operations) // 2
        items = response["items"]
        if len(items) != expected:
            raise ProjectionError("ES Bulk 回执条数不一致")
        for item in items:
            result = item["delete" if deleting else "index"]
            status = result["status"]
            if deleting and status == 404 and "error" not in result:
                continue
            require_complete(result, "chunk_bulk")
            if not 200 <= status < 300 or result.get("error"):
                error = result.get("error") or {}
                raise ProjectionError(
                    f"ES Bulk 单元写入失败 status={status} type={error.get('type')} "
                    f"es_id={result.get('_id')}"
                )


def _legacy_hits(client: Any, index: str, claim: Claim):
    return (
        hit
        for hit in iter_snapshot(client, index, query=_scope(claim), page_size=100)
        if not hit["_id"].startswith(MANAGED_ID_PREFIXES)
    )


def _visible(client: Any, index: str, claim: Claim, desired: set[str]) -> bool:
    if not client.indices.exists(index=index):
        return not claim.issued and not desired
    expected = {
        physical_id(claim.document_id, claim.data.chunk_id, slot): slot for slot in claim.issued
    }
    actual = {}
    for hit in iter_snapshot(client, index, query=_scope(claim), page_size=100):
        if hit["_id"] not in expected:
            return False
        row = hit["_source"]
        if "pending_status" in row or row.get("content_revision") != claim.revision:
            return False
        actual[hit["_id"]] = not row.get(DELETE_MARKER, False)
    return all(actual.get(key) == (slot in desired) for key, slot in expected.items())


def _operations(
    claim: Claim, desired: set[str], profile: IndexProfile, index: str,
    actions: list[dict] | None = None,
) -> tuple[list[dict], list[float] | None]:
    sources = {}
    if desired and claim.data.reference_only:
        # 父块和来源块供列表、Wiki 和召回引用回读，不生成向量和检索单元。
        meta = profile.chunk.metadata
        sources[PLAIN_SLOT] = {
            "page_content": profile.chunk.page_content,
            "metadata": meta,
            "chunk_type": claim.data.chunk_type,
        }
    elif desired:
        if actions is None:
            with handle_chunk_embedding_length():
                actions = list(profile.store.prepare_chunks([profile.chunk]).actions)
        for action in actions:
            source = action["_source"]
            slot = (
                f"{source['unit_kind']}:{source['unit_index']}"
                if "unit_kind" in source
                else PLAIN_SLOT
            )
            sources[slot] = source
        if sources.keys() != desired:
            raise ProjectionError("本修订缺少预期的 ES 单元")
    sample = next((src["vector"] for src in sources.values() if src.get("vector")), None)
    operations = []
    for slot in claim.issued:
        es_id = physical_id(claim.document_id, claim.data.chunk_id, slot)
        source = sources.get(slot)
        if source is None:
            source = {
                DELETE_MARKER: True,
                "metadata": {
                    "document_id": str(claim.document_id),
                    "knowledge_id": str(claim.knowledge_id),
                    "doc_id": claim.data.chunk_id,
                    "status": 0,
                },
            }
        else:
            source[DELETE_MARKER] = False
            if slot != PLAIN_SLOT:
                source["unit_id"] = es_id
        source["content_revision"] = claim.revision
        operations.extend(
            [
                {
                    "index": {
                        "_index": index,
                        "_id": es_id,
                        "version": claim.revision + 1,
                        "version_type": "external_gte",
                    }
                },
                source,
            ]
        )
    return operations, sample


def _ensure_index(client, profile, index, sample, *, desired):
    if not desired or client.indices.exists(index=index):
        return
    try:
        if sample is None and profile.chunk.metadata.get("chunk_type") in {"parent", "source"}:
            profile.store.create_collection(None, defer_dimension=True)
        else:
            profile.store.create_collection(sample)
    except BadRequestError as exc:
        reason = exc.body.get("error", {}) if isinstance(exc.body, dict) else {}
        if (not isinstance(reason, dict)
                or reason.get("type") != "resource_already_exists_exception"):
            raise


def project_claim(
    runtime: ProcessRuntime, claim: Claim, *, api_loop: asyncio.AbstractEventLoop | None = None,
) -> bool:
    profile = _resolve_profile(runtime, claim, api_loop=api_loop)
    desired = _desired_slots(claim, profile)
    with runtime.database.sync_session() as db, db.begin():
        reserved = reserve_slots(db, claim, desired, profile_key(profile, claim))
    if reserved is None:
        if claim.recovery_only:
            raise ProjectionError("末次索引租约已过期且配置已变化")
        return False
    if claim.recovery_only and set(reserved.issued) != set(claim.issued):
        raise ProjectionError("末次索引租约未登记全部预期位置")
    claim = reserved
    client = runtime.elasticsearch.sync_client()
    index = profile.index or collection_name_for_knowledge(claim.knowledge_id)
    if (claim.recovery_only or claim.attempts > 1) and _visible(client, index, claim, desired):
        return True
    if claim.recovery_only:
        raise ProjectionError("末次索引租约已过期，投影尚未完整可见")

    operations, sample = _operations(claim, desired, profile, index)
    if operations:
        _ensure_index(client, profile, index, sample, desired=bool(desired))
        # 首批 embedding 延迟期间，整篇文档可能已被清理。先建好映射再复核写入资格。
        with runtime.database.sync_session() as db:
            if not db.scalar(select(Chunk.chunk_id).where(*claim_matches(claim))):
                return False
        if desired or client.indices.exists(index=index):
            _checked_bulk(client, operations)
    if client.indices.exists(index=index):
        deletes = [
            {
                "delete": {
                    "_index": index,
                    "_id": hit["_id"],
                    "if_seq_no": hit["_seq_no"],
                    "if_primary_term": hit["_primary_term"],
                }
            }
            for hit in _legacy_hits(client, index, claim)
        ]
        _checked_bulk(client, deletes, deleting=True)
    return True


def acknowledge(
    runtime: ProcessRuntime,
    claim: Claim,
    error: str | None,
    *,
    terminal: bool = False,
) -> bool:
    with runtime.database.sync_session() as db, db.begin():
        document = document_for_update(db, claim.document_id, claim.knowledge_id)
        if document is None or document.chunks_delete_requested_at is not None:
            return False
        budget = claim.attempts if terminal else runtime.settings.kb_chunk_es_max_attempts
        row = write_receipt(db, claim, error, budget)
        if row is None:
            return False
        if error is None:
            settle_count(document, row)
            db.flush([row])
        else:
            note_index_retry(document, row)
        index_receipts(db, document, (row,))
        complete_batch(db, document)
        status = row.index_status
    record_index_receipts((status,))
    return error is None


def record_failure(runtime: ProcessRuntime, claim: Claim, exc: Exception) -> None:
    # 逐块错误在本层消化，由事务提交后的回执决定整组失败或重试。
    note(exc=exc)
    invalid_length = isinstance(exc, KnowledgeError) and exc.code == "KB_CHUNK_MODEL_INPUT_RANGE"
    detail = str(exc) if isinstance(exc, ProjectionError) else type(exc).__name__
    if invalid_length:
        detail = json.dumps({"code": exc.code, "params": dict(exc.params)})
    elif reason := model_progress_reason(exc):
        detail = json.dumps({"model_message": reason}, ensure_ascii=False)
    # ES 原因可能带用户正文或向量，仅保留诊断字段。
    logger.error(
        "索引投影失败 document_id=%s chunk_id=%s revision=%s attempt=%s "
        "type=%s status=%s trace_id=%s cause=%s",
        claim.document_id, claim.data.chunk_id, claim.revision, claim.attempts,
        type(exc).__name__, getattr(exc, "status_code", None),
        getattr(exc, "request_id", None) or getattr(exc, "trace_id", None), detail,
        exc_info=not isinstance(exc, ProjectionError),
    )
    acknowledge(runtime, claim, detail, terminal=invalid_length or model_admission_denied(exc))


def index_interactive(
    runtime: ProcessRuntime, document_id: uuid.UUID, key: str, revision: int,
    loop: asyncio.AbstractEventLoop,
) -> None:
    """精确领取用户刚写的修订；已被后台领取就等同一份回执。"""
    with runtime.database.sync_session() as db, db.begin():
        claims = claim_chunks(
            db, 1, runtime.settings.kb_chunk_es_lease_seconds,
            runtime.settings.kb_chunk_es_max_attempts,
            target=(document_id, key, revision),
        )
    if not claims:
        return
    claim = claims[0]
    try:
        if not project_claim(runtime, claim, api_loop=loop):
            return
    except Exception as exc:
        record_failure(runtime, claim, exc)
        return
    acknowledge(runtime, claim, None)
