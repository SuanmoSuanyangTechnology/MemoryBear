"""Shared lock order and document progress settlement for Wiki transactions."""

from __future__ import annotations

import uuid
from collections import Counter

from sqlalchemy import select

from ...models.owned import Document, Knowledge, WikiDocumentPageTask, WikiDocumentState
from ...models.references import Workspace
from ...rag.wiki.config import WikiError, WikiSuperseded
from ...utils.datetime_utils import utcnow_naive
from ...utils.progress import add_progress, revise_latest_progress, without_progress
from ...utils.progress_errors import failure, update_retry


def as_uuid(value) -> uuid.UUID:
    return value if isinstance(value, uuid.UUID) else uuid.UUID(str(value))


def lock_knowledge(session, kb_id, expected_scope=None, *, allow_deleted=False):
    """All Wiki writers lock KB, then documents/states, then pages in ID order."""
    knowledge = session.scalar(
        select(Knowledge)
        .where(Knowledge.id == as_uuid(kb_id))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if knowledge is None or (knowledge.status == 2 and not allow_deleted) or knowledge.is_folder:
        raise WikiSuperseded("WIKI_KNOWLEDGE_UNAVAILABLE", retryable=False)
    workspace = session.get(Workspace, knowledge.workspace_id)
    if workspace is None:
        raise WikiError("WIKI_WORKSPACE_UNAVAILABLE", retryable=False)
    scope = {"kb_id": knowledge.id, "workspace_id": workspace.id, "tenant_id": workspace.tenant_id}
    if expected_scope and any(scope[k] != as_uuid(expected_scope[k]) for k in scope):
        raise WikiError("WIKI_SCOPE_MISMATCH", retryable=False)
    return knowledge, scope


def lock_document(session, kb_id, document_id):
    document = session.scalar(
        select(Document)
        .where(Document.id == as_uuid(document_id), Document.kb_id == as_uuid(kb_id))
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if document is None:
        raise WikiSuperseded("WIKI_DOCUMENT_UNAVAILABLE", retryable=False)
    state = session.scalar(
        select(WikiDocumentState)
        .where(WikiDocumentState.document_id == document.id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    return document, state


def lock_documents(session, kb_id, document_ids, *, allow_missing=False):
    ids = {as_uuid(value) for value in document_ids}
    if not ids:
        return {}, {}
    documents = {
        row.id: row
        for row in session.scalars(
            select(Document)
            .where(Document.kb_id == as_uuid(kb_id), Document.id.in_(ids))
            .order_by(Document.id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    if not allow_missing and set(documents) != ids:
        raise WikiSuperseded("WIKI_DOCUMENT_UNAVAILABLE", retryable=False)
    states = {
        row.document_id: row
        for row in session.scalars(
            select(WikiDocumentState)
            .where(WikiDocumentState.document_id.in_(list(documents)))
            .order_by(WikiDocumentState.document_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    }
    return documents, {key: states.get(key) for key in ids}


def require_round(document, state, version, *, allow_inactive=False):
    if (
        state is None
        or state.requested_version != version
        or document.chunks_delete_requested_at is not None
        or document.run == 2
        or state.status in {"cancelled", "failed"}
        or (not allow_inactive and document.status != 1)
    ):
        raise WikiSuperseded("WIKI_ROUND_SUPERSEDED", retryable=False)


def append_log(document, message):
    current = document.progress_msg
    if message == failure("Wiki 生成", retry=True):
        document.progress_msg = update_retry(current, "Wiki 生成", retry=True)
    else:
        # 同一轮多个页面可能同时上报相同故障。只保留一条提示及最新汇总。
        if message.startswith("Wiki ") and (
            "未完成，" in message or "失败：" in message or "生成失败。" in message
        ):
            current = without_progress(current, message)
            current = update_retry(current, "Wiki 生成", retry=False)
        elif message.startswith((
            "Wiki 内容提取完成", "已取消本次 Wiki", "Wiki 页面处理结束", "Wiki 整理完成",
        )):
            current = update_retry(current, "Wiki 生成", retry=False)
        document.progress_msg = add_progress(current, message)
    document.updated_at = utcnow_naive()


def record_page_plan(document, state, planned):
    """本轮只向用户展示生成或更新的页面，撤回仍由任务表跟踪。"""
    progress = state.map_progress or {}
    previous = progress.get("planned_pages")
    if previous == planned:
        return
    state.map_progress = {**progress, "planned_pages": planned}
    prefix = "已整理 Wiki 主题，计划处理 "
    message = f"{prefix}{planned} 页" if planned else "本轮没有需要生成的 Wiki 页面"
    if previous:
        # 原文校验可能将本轮更新改为撤回，不能在日志中留下两份计划。
        document.progress_msg = revise_latest_progress(
            document.progress_msg, f"{prefix}{previous} 页", message
        )
    elif planned:
        append_log(document, message)


def current_tasks(session, state):
    return list(
        session.scalars(
            select(WikiDocumentPageTask)
            .where(
                WikiDocumentPageTask.document_id == state.document_id,
                WikiDocumentPageTask.requested_version == state.requested_version,
            )
            .order_by(WikiDocumentPageTask.page_id)
        )
    )


def settle_wiki_failure(document: Document, state: WikiDocumentState) -> None:
    # 来源已经写入时，Wiki 失败只记录到 Wiki 轮次和处理日志。
    document.run, document.progress = 0, 1.0 if state.source_ready else -1.0


def settle_progress(session, document, state):
    """The caller holds the document lock; results, progress and log commit together."""
    if document.run == 2 or state.status == "cancelled":
        return
    started = getattr(document, "process_begin_at", None)
    if started is not None:
        document.process_duration = max(0.0, (utcnow_naive() - started).total_seconds())
    tasks = current_tasks(session, state)
    counts = Counter(task.status for task in tasks)
    finished = counts["succeeded"] + counts["failed"] + counts["skipped"]
    total = len(tasks)
    if state.status == "failed" and state.mapped_version != state.requested_version:
        settle_wiki_failure(document, state)
        return
    if not state.plan_ready or state.mapped_version != state.requested_version:
        return
    # 结算与进度条仍须等待撤回完成。页数只反映本轮生成或更新的目标。
    pages = Counter(t.status for t in tasks if getattr(t, "operation", "upsert") == "upsert")
    previous = (state.status, document.run, document.progress)
    if finished == total:
        success_status = (
            "ready"
            if pages or getattr(state, "operation", "upsert") == "retract"
            else "skipped"
        )
        state.status = "failed" if counts["failed"] else success_status
        state.stage = "complete"
        if counts["failed"]:
            settle_wiki_failure(document, state)
        else:
            document.run, document.progress = 0, 1.0
    else:
        base = 0.8 if state.processing_mode == "source" else 0.2
        document.progress = max(state.last_progress, base + (0.99 - base) * finished / total)
        document.run = 1
        state.status, state.stage = "running", "reducing"
    state.last_progress = document.progress
    if previous != (state.status, document.run, document.progress):
        # 具体原因可能隔开两次计数，只替换过程行，保留独立的计划行和原因。
        document.progress_msg = without_progress(document.progress_msg, "Wiki 页面处理中")
        if finished < total:
            processed = pages["succeeded"] + pages["failed"] + pages["skipped"]
            message = f"Wiki 页面处理中，已处理 {processed} 页" if processed else "Wiki 页面处理中"
        elif not pages and not counts["failed"]:
            message = "Wiki 整理完成，本次没有需要更新的页面"
        elif pages["succeeded"]:
            message = f"Wiki 页面处理结束，成功 {pages['succeeded']} 页"
        else:
            # 已单独记录原因或跳过提示。
            document.updated_at = utcnow_naive()
            return
        append_log(document, message)


def state_delivery(state):
    return {
        "kb_id": str(state.kb_id),
        "document_id": str(state.document_id),
        "requested_version": state.requested_version,
        "task_id": state.task_id,
        "operation": state.operation,
    }
