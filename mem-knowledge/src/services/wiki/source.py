"""登记文档来源并交接 Wiki 任务。"""

from __future__ import annotations

import asyncio
import logging

from ...models.owned import Document, Knowledge, WikiDocumentState
from ...parser_configuration import to_runtime
from ...rag.wiki.config import WikiSuperseded, read_wiki_config
from ...repositories.parser_configuration import knowledge_configuration
from ...repositories.wiki import state as repository
from ...repositories.wiki.common import (
    append_log,
    as_uuid,
    lock_document,
    lock_knowledge,
)
from .runtime import transaction

logger = logging.getLogger(__name__)


class WikiHandoffPending(RuntimeError):
    """Source has committed; retry only its Wiki message handoff."""


def _source_start(session, document_id, source_task_id, *, replace=False):
    document = session.get(Document, as_uuid(document_id))
    if document is None or document.status != 1:
        return None
    knowledge = session.get(Knowledge, document.kb_id)
    state = session.get(WikiDocumentState, document.id)
    if state is None and not read_wiki_config(
        to_runtime(knowledge_configuration(knowledge))
    ).enabled:
        return None
    result = repository.source_started(
        session, document.kb_id, document.id, source_task_id, replace=replace
    )
    return result


def begin_source(runtime, document_id, source_task_id):
    return transaction(runtime, _source_start, document_id, source_task_id)


def _incomplete_source(session, document_id, source_task_id):
    document = session.get(Document, as_uuid(document_id))
    if document is None:
        return
    lock_knowledge(session, document.kb_id)
    document, state = lock_document(session, document.kb_id, document.id)
    if state is None:
        return
    if state.source_task_id != source_task_id or document.run == 2:
        raise WikiSuperseded("WIKI_SOURCE_TASK_SUPERSEDED", retryable=False)
    state.source_ready = False
    state.status, state.error_code = "failed", "WIKI_SOURCE_INCOMPLETE"
    state.error_stage = "source"
    from ...repositories.wiki.common import current_tasks

    for task in current_tasks(session, state):
        task.status, task.error_code, task.error_stage = "failed", state.error_code, "source"
    # 已导入的问答保留导入结果，Wiki 仍要求来源完整。
    state.last_progress = -1.0
    append_log(
        document, "部分问答未导入，Wiki 暂未生成。请检查问答表的前两列"
    )


def incomplete_source(runtime, document_id, source_task_id):
    """Keep the source import result while recording the independent Wiki failure."""
    transaction(runtime, _incomplete_source, document_id, source_task_id)


def prepare_source_dispatch(runtime, document_id, source_task_id):
    return transaction(runtime, _source_start, document_id, source_task_id, replace=True)


def _source_complete(session, document_id, source_task_id):
    document = session.get(Document, as_uuid(document_id))
    if document is None or document.status != 1:
        return None
    return repository.source_completed(session, document.kb_id, document.id, source_task_id)


def _handoff_failed(session, document_id, task_id):
    document = session.get(Document, as_uuid(document_id))
    if document is None:
        return
    lock_knowledge(session, document.kb_id)
    document, state = lock_document(session, document.kb_id, document.id)
    if (
        state
        and state.source_task_id == task_id
        and state.stage == "map_pending"
        and state.batch_id is None
        and not state.publish_confirmed
        and document.run != 2
    ):
        state.last_progress = -1.0
        state.error_code, state.error_stage = "WIKI_DISPATCH_FAILED", "map_pending"
        append_log(
            document, "文档已保存，Wiki 暂未生成。如问题持续，请联系管理员"
        )


def handoff_failed(runtime, document_id, task_id):
    transaction(runtime, _handoff_failed, document_id, task_id)


async def register_chunk_change(runtime, kb_id, document_id, *, incomplete=False):
    """ES 已发生变更；独立记录派生状态失败，不能诱导客户端重复新增分块。"""
    try:
        return await asyncio.to_thread(
            transaction, runtime, repository.chunks_changed, kb_id, document_id,
            incomplete=incomplete,
        )
    except WikiSuperseded:
        # 文档/知识库同时撤回时，由其生命周期负责清理，不能重新生成。
        return None
    except Exception as exc:
        logger.exception(
            "分块变更后 Wiki 登记失败 stage=chunk_wiki_register kb_id=%s document_id=%s "
            "error_type=%s reason=%s", kb_id, document_id, type(exc).__name__, exc,
        )
        return None


async def publish_chunk_change(runtime, delivery):
    if delivery is None:
        return
    from .execution import publish_map

    try:
        await asyncio.to_thread(publish_map, runtime, delivery, terminal_on_failure=True)
    except Exception as exc:
        logger.exception(
            "分块变更已登记，Wiki 投递失败 stage=chunk_wiki_publish kb_id=%s document_id=%s "
            "task_id=%s error_type=%s reason=%s", delivery["kb_id"], delivery["document_id"],
            delivery["task_id"], type(exc).__name__, exc,
        )
