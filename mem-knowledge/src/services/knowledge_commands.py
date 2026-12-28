"""Compatible knowledge command dispatch without task execution bodies."""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING, Any

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..errors import KnowledgeError
from ..models.owned import Document, File
from ..rag.knowledge_graph.config import is_graph_enabled
from ..repositories.parser_configuration import document_configuration
from ..utils.datetime_utils import utcnow_naive
from ..utils.progress import progress_line
from .chunk_batches import batch_identity, set_batch
from .document import ParseDocumentSnapshot, dispatch_parse_result

if TYPE_CHECKING:
    from .knowledge import KnowledgeMutationOutcome

logger = logging.getLogger(__name__)


async def stage_reparse(
    db: AsyncSession, knowledge_id: uuid.UUID,
) -> tuple[tuple[ParseDocumentSnapshot, ...], int]:
    """在换模型事务中固定本轮文档，避免提交后扫入刚上传的新文档。"""
    result = await db.execute(
        select(Document, File.file_key, File.file_name)
        .outerjoin(File, (Document.file_id == File.id) & (File.kb_id == knowledge_id))
        .where(
            Document.kb_id == knowledge_id,
            Document.status == 1,
            # 旧上传尚未确认的原件不能因换模型而提前派发。
            Document.chunk_policy_pending.is_not(True),
            Document.chunks_delete_requested_at.is_(None),
        )
        .order_by(Document.id)
        # 文档进度触发器会反向更新库统计。此时已持有库锁，不能再等待文档锁。
        .with_for_update(of=Document, nowait=True)
        .execution_options(populate_existing=True)
    )
    snapshots = []
    changed = []
    missing = 0
    for document, file_key, file_name in result:
        if (document.active_batch_mode == "append" and document.active_batch_id
                and document.progress >= 0):
            # 追加内容可能只存在于导入消息中，不能用旧原件覆盖，也不能漏掉它后切库。
            raise KnowledgeError.from_code("KB_CONFLICT", diagnostic="QA append in progress")
        changed.append(document.id)
        document.updated_at = utcnow_naive()
        document.chunk_num = 0
        # 与新索引一起切换来源批次。旧 Worker 在提交、失败和交接时均会复核批次。
        qa = bool(file_key) and document_configuration(document).doc_type == "qa"
        task_id = str(uuid.uuid4())
        set_batch(document, batch_identity("qa" if qa else "parse", task_id), "replace")
        document.pending_handoffs = []
        document.chunks_handoff_retry_at = None
        if not file_key:
            missing += 1
            document.active_batch_id = document.active_batch_mode = None
            document.progress = -1
            document.progress_msg = progress_line("原文件不存在，无法重新解析")
            continue
        snapshots.append(ParseDocumentSnapshot(
            document_id=document.id,
            file_key=file_key,
            file_name=file_name or document.file_name,
            qa_knowledge_id=knowledge_id if qa else None,
            reserved_task_id=task_id,
        ))
    if changed:
        from ..processing.state import supersede

        await db.run_sync(supersede, changed)
    return tuple(snapshots), missing


async def dispatch_reparse_snapshots(
    runtime: Any, dispatcher: Any, outcome: KnowledgeMutationOutcome,
) -> bool:
    complete = True
    for snapshot in outcome.reparse_documents:
        result = await dispatch_parse_result(runtime, dispatcher, snapshot, preserve_unknown=True)
        # 本轮已发布或已被更新的批次接管。
        if result.dispatched or (result.publication == "not_attempted" and result.error is None):
            continue
        complete = False
        logger.warning(
            "换模型后重解析未确认派发 document_id=%s publication=%s error=%s",
            snapshot.document_id, result.publication,
            type(result.error).__name__ if result.error else "already_running",
        )
        # 只补记本轮尚未启动的失败。投递结果未知时，消息仍可能被消费。
        if snapshot.reserved_task_id and result.publication in {"not_attempted", "not_published"}:
            async with runtime.database.async_session() as db, db.begin():
                batch = batch_identity(
                    "qa" if snapshot.qa_knowledge_id else "parse", snapshot.reserved_task_id
                )
                await db.execute(
                    update(Document)
                    .where(
                        Document.id == snapshot.document_id,
                        Document.kb_id == outcome.knowledge_id,
                        Document.status == 1,
                        Document.chunks_delete_requested_at.is_(None),
                        Document.active_batch_id == batch,
                        Document.run == 0, Document.progress == 0,
                    )
                    .values(active_batch_id=None, active_batch_mode=None, progress=-1,
                            progress_msg=progress_line("未能开始重新解析，请重试"))
                )
    return complete


async def dispatch_sync(dispatcher: Any, knowledge_id: uuid.UUID) -> str:
    return await dispatcher.send(
        "app.core.rag.tasks.sync_knowledge_for_kb",
        args=[str(knowledge_id)],
        queue="document_tasks",
    )


async def dispatch_graph_transition(
    dispatcher: Any,
    knowledge_id: uuid.UUID,
    previous_enabled: bool,
    parser_config: dict[str, Any] | None,
) -> str | None:
    current_enabled = is_graph_enabled(parser_config)
    if current_enabled == previous_enabled:
        return None
    if not current_enabled:
        return await dispatcher.send(
            "app.core.rag.tasks.clear_all_knowledge_graph_data",
            args=[str(knowledge_id)],
            queue="graphrag_tasks",
        )
    return await dispatcher.send(
        "app.core.rag.tasks.rebuild_evidence_graph_knowledge",
        args=[str(knowledge_id)],
        queue="graphrag_tasks",
    )


__all__ = [
    "dispatch_graph_transition",
    "dispatch_reparse_snapshots",
    "dispatch_sync",
    "stage_reparse",
]
