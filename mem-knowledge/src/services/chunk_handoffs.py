"""恢复已完成源批次到 Wiki 和图谱的交接。"""

from __future__ import annotations

import logging
import uuid
from datetime import timedelta

from sqlalchemy import func, or_, select
from sqlalchemy.orm import lazyload

from ..application.runtime import ProcessRuntime
from ..models.owned import Document, Knowledge, WikiDocumentState
from ..parser_configuration import to_runtime
from ..rag.knowledge_graph import GraphPipeline, is_graph_enabled, resolve_graph_pipeline
from ..rag.wiki.config import WikiError
from ..repositories.chunks import database_now, document_for_update
from ..repositories.parser_configuration import knowledge_configuration
from ..tasks.dispatch import TaskDispatcher
from ..utils.progress import add_progress, without_progress
from ..utils.progress_errors import failure, update_retry
from .wiki import source
from .wiki.execution import publish_map

logger = logging.getLogger(__name__)
GRAPH_TASK = "app.core.rag.tasks.sync_evidence_graph_document"
HANDOFF_RETRY_SECONDS = 60


def graph_config(runtime: ProcessRuntime, kb_id: uuid.UUID) -> dict | None:
    with runtime.database.sync_session() as db:
        knowledge = db.get(Knowledge, kb_id)
        if knowledge is None or knowledge.status != 1:
            return None
        config = to_runtime(knowledge_configuration(knowledge))
    if not is_graph_enabled(config) or resolve_graph_pipeline(config) is not GraphPipeline.EVIDENCE:
        return None
    return config


def dispatch_manual_graph(
    runtime: ProcessRuntime, kb_id: uuid.UUID, document_id: uuid.UUID
) -> None:
    try:
        if graph_config(runtime, kb_id) is not None:
            TaskDispatcher(runtime=runtime).send_sync(
                GRAPH_TASK,
                args=[str(kb_id), str(document_id)],
            )
    except Exception:
        logger.exception("手工分块变更后的图谱任务派发失败 document_id=%s", document_id)


def _matching(document: Document | None, batch: str, sink: str) -> bool:
    return (
        document is not None
        and document.last_completed_batch_id == batch
        and document.active_batch_id is None
        and document.chunks_delete_requested_at is None
        and sink in document.pending_handoffs
    )


def graph_handoff_pending(runtime, kb_id: str, document_id: str, batch: str) -> bool:
    with runtime.database.sync_session() as db:
        document = db.get(Document, uuid.UUID(document_id))
        return bool(
            document is not None
            and str(document.kb_id) == kb_id
            and _matching(document, batch, "graph")
        )


def handoff_progress(
    runtime: ProcessRuntime, kb_id, document_id, batch: str, *,
    sink: str, retry: bool, advice: str | None = None,
) -> None:
    """只更新当前文档的待处理批次，行被占用时跳过，避免干扰业务事务。"""
    with runtime.database.sync_session() as db, db.begin():
        doc = db.scalar(
            select(Document).options(lazyload("*"))
            .where(
                Document.id == uuid.UUID(str(document_id)),
                Document.kb_id == uuid.UUID(str(kb_id)),
            )
            .with_for_update(skip_locked=True)
        )
        if not _matching(doc, batch, sink) or doc.run == 2 or doc.status != 1:
            return
        if sink != "graph":
            doc.progress_msg = update_retry(doc.progress_msg, "提交 Wiki 任务", retry=True)
            return
        message = _clear_graph_notice(doc.progress_msg)
        if retry:
            doc.progress_msg = update_retry(message, "知识图谱更新", retry=True)
        else:
            doc.progress_msg = add_progress(message, failure("知识图谱更新", advice))


def _clear_graph_notice(current: str | None) -> str:
    return without_progress(current, "知识图谱更新失败", "知识图谱更新暂未完成")


def acknowledge_handoff(runtime, document_id: uuid.UUID, batch: str, sink: str) -> None:
    with runtime.database.sync_session() as db, db.begin():
        document = document_for_update(db, document_id)
        if _matching(document, batch, sink):
            if sink == "graph":
                document.graph_source_batch_id = batch
                document.progress_msg = _clear_graph_notice(document.progress_msg)
            else:
                document.progress_msg = update_retry(
                    document.progress_msg, "提交 Wiki 任务", retry=False
                )
            document.pending_handoffs = [key for key in document.pending_handoffs if key != sink]


def _wiki_handoff(runtime: ProcessRuntime, kb: uuid.UUID, doc: uuid.UUID, batch: str, sink: str):
    with runtime.database.sync_session() as db, db.begin():
        db.get(Knowledge, kb, with_for_update=True)
        document = document_for_update(db, doc, kb)
        if not _matching(document, batch, sink):
            return
        if document.status != 1:
            if document.progress == 0.8:
                document.progress = 1.0
            delivery = None
        elif sink == "wiki_incomplete":
            source._incomplete_source(db, doc, batch.split(":", 1)[1])
            delivery = None
        else:
            delivery = source._source_complete(db, doc, batch.split(":", 1)[1])
        if delivery is None and document.progress == 0.8:
            # Wiki 已停用或本轮无需投递，源处理已经完成。
            document.progress = 1.0
    publish_map(runtime, delivery)
    acknowledge_handoff(runtime, doc, batch, sink)


def _fail_wiki_handoff(runtime, kb_id, doc_id, batch, sink, error_code):
    with runtime.database.sync_session() as db, db.begin():
        db.get(Knowledge, kb_id, with_for_update=True)
        doc = document_for_update(db, doc_id, kb_id)
        if not _matching(doc, batch, sink):
            return
        state = db.get(WikiDocumentState, doc_id)
        if state is not None and state.source_task_id == batch.split(":", 1)[1]:
            state.status = "failed"
            state.error_code = error_code
            state.error_stage = "source"
            # 源块已索引。可按现有 Wiki 重试入口恢复派生步骤。
            state.source_ready = True
            state.last_progress = -1.0
        doc.run = 0
        # 源文档分块已经完成。Wiki 交接失败只记录 Wiki 结果，不能把文档行
        # 重新标记为失败，否则已生成的分块会再次从列表中消失。
        doc.progress = 1.0
        doc.progress_msg = add_progress(
            update_retry(doc.progress_msg, "提交 Wiki 任务", retry=False),
            "分块已保存，Wiki 暂未生成。如问题持续，请联系管理员",
        )
        doc.pending_handoffs = [key for key in doc.pending_handoffs if key != sink]


def _handoff_retry_notice(runtime, kb, doc, batch, sink) -> None:
    # resume_handoffs 已登记下次处理时间。提示写入失败不影响其余任务的派发。
    try:
        handoff_progress(runtime, kb, doc, batch, sink=sink, retry=True)
    except Exception:
        logger.exception("未能更新下游重试提示 document_id=%s", doc)


def resume_handoffs(runtime: ProcessRuntime) -> None:
    with runtime.database.sync_session() as db, db.begin():
        now = db.scalar(select(database_now()))
        rows = db.scalars(
            select(Document)
            .options(lazyload("*"))
            .where(
                Document.active_batch_id.is_(None),
                Document.last_completed_batch_id.is_not(None),
                Document.chunks_delete_requested_at.is_(None),
                func.cardinality(Document.pending_handoffs) > 0,
                or_(
                    Document.chunks_handoff_retry_at.is_(None),
                    Document.chunks_handoff_retry_at <= now,
                ),
            )
            .order_by(Document.chunks_handoff_retry_at.nulls_first(), Document.id)
            .limit(16)
            .with_for_update(skip_locked=True)
        )
        pending = []
        for row in rows:
            pending.append(
                (row.kb_id, row.id, row.last_completed_batch_id, tuple(row.pending_handoffs))
            )
            row.chunks_handoff_retry_at = now + timedelta(seconds=HANDOFF_RETRY_SECONDS)
    for kb, doc, batch, sinks in pending:
        for sink in sinks:
            try:
                if sink == "graph":
                    if graph_config(runtime, kb) is None:
                        acknowledge_handoff(runtime, doc, batch, sink)
                        continue
                    TaskDispatcher(runtime=runtime).send_sync(
                        GRAPH_TASK,
                        args=[str(kb), str(doc)],
                        kwargs={"source_batch_id": batch},
                        task_id=str(uuid.uuid5(doc, f"graph:{batch}")),
                    )
                else:
                    _wiki_handoff(runtime, kb, doc, batch, sink)
            except WikiError as exc:
                if not exc.retryable and sink.startswith("wiki"):
                    _fail_wiki_handoff(runtime, kb, doc, batch, sink, exc.code)
                else:
                    _handoff_retry_notice(runtime, kb, doc, batch, sink)
                logger.warning(
                    "Wiki 交接失败 document_id=%s batch=%s code=%s retryable=%s",
                    doc,
                    batch,
                    exc.code,
                    exc.retryable,
                )
            except Exception:
                _handoff_retry_notice(runtime, kb, doc, batch, sink)
                logger.exception(
                    "分块下游交接失败 document_id=%s batch=%s sink=%s", doc, batch, sink
                )
