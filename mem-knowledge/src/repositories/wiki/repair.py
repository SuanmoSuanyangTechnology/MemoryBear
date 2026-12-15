"""只检查清单指定的历史 Map。预览无写锁，接管时按库、文档、状态重新核验。"""

from datetime import timedelta
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, NaiveDatetime, model_validator
from sqlalchemy import func, select
from sqlalchemy.orm import aliased

from ...models.owned import Document, Knowledge, WikiDocumentState, WikiPage, WikiPageSource
from ...models.references import Workspace
from ...parser_configuration import to_runtime
from ...rag.wiki.config import (
    UNAVAILABLE_PAGE_CONTENT,
    WikiError,
    generation_config_hash,
    read_wiki_config,
)
from ...rag.wiki.pipeline import reduce_input, require_refs
from ..parser_configuration import knowledge_configuration
from . import claims
from .common import append_log, current_tasks, lock_documents, lock_knowledge
from .read import published_source, scoped_pages


class LegacyMap(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    document_id: UUID
    task_id: UUID
    batch_id: UUID
    requested_version: int = Field(strict=True, gt=0)
    claimed_at: NaiveDatetime
    updated_at: NaiveDatetime
    config_hash: str = Field(pattern=r"^[0-9a-f]{64}$")


class RepairManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    operation_id: UUID
    database: str = Field(min_length=1)
    tenant_id: UUID
    workspace_id: UUID
    kb_id: UUID
    documents: tuple[LegacyMap, ...] = Field(min_length=1, max_length=60)

    @model_validator(mode="after")
    def distinct_work(self):
        if len({x.document_id for x in self.documents}) != len(self.documents):
            raise ValueError("清单包含重复文档")
        return self

    @property
    def scope(self):
        return self.model_dump(include={"tenant_id", "workspace_id", "kb_id"})


def _knowledge(session, manifest, *, lock):
    if session.scalar(select(func.current_database())) != manifest.database:
        raise WikiError("WIKI_REPAIR_DATABASE_MISMATCH", retryable=False)
    if lock:
        lock_knowledge(session, manifest.kb_id, expected_scope=manifest.scope)
    knowledge = session.scalar(
        select(Knowledge)
        .join(Workspace, Workspace.id == Knowledge.workspace_id)
        .where(
            Knowledge.id == manifest.kb_id,
            Knowledge.workspace_id == manifest.workspace_id,
            Workspace.tenant_id == manifest.tenant_id,
            Workspace.is_active.is_(True),
            Knowledge.status == 1,
        )
    )
    if knowledge is None or knowledge.is_folder:
        raise WikiError("WIKI_REPAIR_SCOPE_MISMATCH", retryable=False)
    return knowledge


def _config(knowledge):
    config = to_runtime(knowledge_configuration(knowledge))
    if knowledge.llm_id is None or not read_wiki_config(config).enabled:
        raise WikiError("WIKI_REPAIR_DISABLED", retryable=False)
    return generation_config_hash(knowledge.llm_id, config)


def _reason(item, document, state, config_hash, cutoff):
    # 此入口仅用于已确认卡在 running/map_pending、尚无计划的历史轮次。
    # 新批次的领后未开工和计划后退出由在线巡检恢复。
    if document is None or state is None:
        return "missing"
    if state.requested_version != item.requested_version or state.task_id != str(item.task_id):
        return "round_changed"
    if document.status != 1 or document.run != 1 or state.status != "running":
        return "inactive_or_settled"
    if state.batch_id != item.batch_id or state.lease_until is not None:
        return "owner_changed"
    if (
        state.operation != "upsert"
        or state.stage != "map_pending"
        or not state.source_ready
        or state.plan_ready
        or state.mapped_version >= item.requested_version
        or state.next_retry_at is not None
    ):
        return "stage_changed"
    if state.config_hash != item.config_hash or config_hash != item.config_hash:
        return "config_changed"
    if state.claimed_at != item.claimed_at or state.updated_at != item.updated_at:
        return "record_changed"
    if max(state.claimed_at, state.updated_at) > cutoff:
        return "recent_activity"
    return "eligible"


def _cutoff(session, settings):
    # 旧版本没有持续更新的 PG 租期。保留完整旧任务上限及一个租期作为安全余量。
    seconds = max(3600, settings.kb_task_time_limit_seconds, settings.kb_wiki_map_ack_seconds)
    return claims.db_now(session) - timedelta(seconds=seconds + claims.LEASE_SECONDS)


def _valid_references(source, catalog=None):
    """所有发布素材均须能被详情解析。目标文档还应匹配从当前索引重建的原文证据。"""
    try:
        refs = source.chunk_refs
        if not isinstance(refs, list) or not refs:
            return False
        handles = set()
        for chunk in refs:
            handle = chunk["ref"]
            if (
                not all(
                    isinstance(value, str) and value.strip()
                    for value in (handle, chunk["chunk_id"], chunk["text"])
                )
                or handle in handles
            ):
                return False
            handles.add(handle)
            if catalog is not None:
                current = catalog.get(handle)
                if not current or any(
                    chunk.get(key, "") != current.get(key, "")
                    for key in ("chunk_id", "text", "heading")
                ):
                    return False
        if not isinstance(source.facts, list) or not isinstance(source.source_context, dict):
            return False
        summary = source.source_context.get("summary")
        if summary is not None:
            require_refs(summary["source_refs"], handles, complete=True)
        reduce_input(
            {
                "sources": [
                    {
                        "document_id": str(source.document_id),
                        "title": source.source_context.get("title", ""),
                        "version": source.document_wiki_version,
                        "facts": source.facts,
                        "chunk_refs": refs,
                        "source_context": source.source_context,
                    }
                ]
            }
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return False
    return True


def _verified_pages(session, scope, state, catalog):
    expected = {
        t.page_id
        for t in current_tasks(session, state)
        if t.operation == "upsert" and t.status == "succeeded"
    }
    if not expected:
        return 0, 0
    source = aliased(WikiPageSource)
    rows = session.scalars(
        select(source)
        .select_from(WikiPage)
        .join(source, source.page_id == WikiPage.id)
        .where(
            WikiPage.id.in_(expected),
            scoped_pages(scope),
            func.length(func.trim(WikiPage.content)) > 0,
            WikiPage.content != UNAVAILABLE_PAGE_CONTENT,
            source.kb_id == state.kb_id,
            published_source(source),
        )
        .execution_options(yield_per=32)
    )
    included, invalid = set(), set()
    for row in rows:
        target = row.document_id == state.document_id
        if target and row.document_wiki_version == state.requested_version:
            included.add(row.page_id)
        if not _valid_references(row, catalog if target else None):
            invalid.add(row.page_id)
    return len(expected), len(included - invalid)


def _completed(doc, state, item):
    return (
        state.status == "ready"
        and state.stage == "complete"
        and state.source_ready
        and state.operation == "upsert"
        and state.plan_ready
        and state.mapped_version == item.requested_version
        and doc.status == 1
        and doc.run == 0
        and doc.progress == 1
    )


def _documents(session, manifest, items):
    rows = session.execute(
        select(Document, WikiDocumentState)
        .join(WikiDocumentState, WikiDocumentState.document_id == Document.id)
        .where(
            Document.id.in_([i.document_id for i in items]),
            Document.kb_id == manifest.kb_id,
            WikiDocumentState.kb_id == manifest.kb_id,
            WikiDocumentState.tenant_id == manifest.tenant_id,
            WikiDocumentState.workspace_id == manifest.workspace_id,
        )
    )
    return {doc.id: (doc, state) for doc, state in rows}


def verify_pages(session, manifest, item, context, catalog):
    """索引读取结束后重新取得短快照，禁止用已变更轮次的新页面证明旧任务成功。"""
    session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    _knowledge(session, manifest, lock=False)
    doc, state = _documents(session, manifest, [item]).get(item.document_id, (None, None))
    if state is None:
        return {"result": "missing"}
    if (
        state.requested_version != item.requested_version
        or state.task_id != str(item.task_id)
        or doc.file_name != context["title"]
        or state.input_hash != context["input_hash"]
        or state.config_hash != item.config_hash
    ):
        return {"result": "round_changed"}
    if not _completed(doc, state, item):
        return {"result": "unverified"}
    expected, verified = _verified_pages(session, manifest.scope, state, catalog)
    return {
        "expected_pages": expected,
        "verified_pages": verified,
        "result": "verified" if expected and expected == verified else "check_output",
    }


def inspect_manifest(session, manifest, items, settings, *, verify=False):
    """只读快照内核对文档、轮次及已发布结果。输出不包含正文。"""
    session.connection(execution_options={"isolation_level": "REPEATABLE READ"})
    knowledge = _knowledge(session, manifest, lock=False)
    config_hash = None if verify else _config(knowledge)
    cutoff = _cutoff(session, settings)
    by_id = _documents(session, manifest, items)
    config = read_wiki_config(to_runtime(knowledge_configuration(knowledge))) if verify else None
    result, contexts = [], {}
    for item in items:
        doc, state = by_id.get(item.document_id, (None, None))
        entry = {"document_id": str(item.document_id), "original_batch_id": str(item.batch_id)}
        result.append(entry)
        if not state:
            entry["result"] = "missing"
            continue
        entry.update(
            status=state.status,
            stage=state.stage,
            chunks=doc.chunk_num,
            mapped_version=state.mapped_version,
            progress=doc.progress,
        )
        if not verify:
            entry["result"] = _reason(item, doc, state, config_hash, cutoff)
        elif state.requested_version != item.requested_version or state.task_id != str(
            item.task_id
        ):
            entry["result"] = "round_changed"
        elif _completed(doc, state, item):
            entry["result"] = "unverified"
            contexts[item.document_id] = {
                "title": doc.file_name,
                "input_hash": state.input_hash,
                "language": config.language,
                "extract_prompt": config.extract_prompt,
            }
        else:
            entry["result"] = "unverified"
    return result, contexts


def claim_legacy(session, manifest, items, settings):
    """调用者须已独占这些文档的 Redis 租约。任一身份变化都回滚整个选择。"""
    if not items or len(items) > settings.kb_wiki_batch_size:
        raise WikiError("WIKI_REPAIR_SELECTION_CHANGED", retryable=False)
    knowledge = _knowledge(session, manifest, lock=True)
    config_hash = _config(knowledge)
    documents, states = lock_documents(session, manifest.kb_id, [i.document_id for i in items])
    cutoff = _cutoff(session, settings)
    sizes = ((item, documents[item.document_id].chunk_num) for item in items)
    if len(
        claims.batch_prefix(sizes, settings.kb_wiki_batch_size, settings.kb_wiki_batch_max_chunks)
    ) != len(items):
        raise WikiError("WIKI_REPAIR_SELECTION_CHANGED", retryable=False)
    for item in items:
        state = states.get(item.document_id)
        if (
            state is None
            or _reason(item, documents.get(item.document_id), state, config_hash, cutoff)
            != "eligible"
            or any(getattr(state, k) != v for k, v in manifest.scope.items())
        ):
            raise WikiError("WIKI_REPAIR_SELECTION_CHANGED", retryable=False)
    docs = claims.assign([states[i.document_id] for i in items], claims.db_now(session))
    for item in items:
        append_log(
            documents[item.document_id],
            f"Wiki Map recovery {manifest.operation_id} "
            f"from {item.batch_id} to {docs[0]['batch_id']}.",
        )
    return docs
