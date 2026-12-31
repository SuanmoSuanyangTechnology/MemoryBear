"""Batch rechunk uses the same document task, claim and batch registration as single rechunk."""

import asyncio
from collections.abc import Awaitable, Callable
from uuid import UUID

from sqlalchemy import and_, select

from ..api.dependencies import Principal
from ..application.runtime import ProcessRuntime
from ..errors import KnowledgeError
from ..models.owned import FILE_ROLE_SOURCE, Document, DocumentParserConfig, File, Knowledge
from ..repositories.document import DocumentBatchScope
from ..tasks.dispatch import BatchRechunkQAError
from .chunk_batches import processing_busy
from .chunk_policy import confirm_pending_document
from .document import ParseDispatchResult, ParseDocumentSnapshot
from .document_v1 import DISPATCH_ERROR_CODES, dispatch_processing_result, processing_status

_DISPATCH_FAILURES = {
    "already_processing": "KB_DOCUMENT_ALREADY_PROCESSING",
    **DISPATCH_ERROR_CODES,
    "submitted": None,
}


def _dispatch_failure(result: ParseDispatchResult) -> str | None:
    # A worker or a delete can win the race between preflight and locked batch registration.
    if isinstance(result.error, BatchRechunkQAError):
        return "KB_DOCUMENT_QA_RECHUNK_UNSUPPORTED"
    if isinstance(result.error, KnowledgeError):
        if result.error.code == "KB_CONFLICT":
            return "KB_DOCUMENT_ALREADY_PROCESSING"
        if result.error.code == "KB_DOCUMENT_NOT_FOUND":
            return "KB_DOCUMENT_UNAVAILABLE"
    status, _ = processing_status(result)
    return _DISPATCH_FAILURES[status]


async def _confirm_policy(
    runtime: ProcessRuntime, scope: DocumentBatchScope, document_id: UUID,
) -> None:
    async with runtime.database.async_session() as db:
        document = await db.scalar(select(Document).where(
            Document.id == document_id,
            Document.kb_id == scope.library_query().scalar_subquery(),
            Document.chunks_delete_requested_at.is_(None),
        ))
        if document is None:
            raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
        await confirm_pending_document(db, document)
        await db.commit()


async def rechunk_documents(
    runtime: ProcessRuntime, kb_id: UUID, document_ids: list[UUID], principal: Principal,
    can_continue: Callable[[], Awaitable[bool]],
) -> dict[UUID, str]:
    """Return failures only. Workers read each document's saved configuration on pickup."""
    config = DocumentParserConfig.__table__.c
    async with runtime.database.async_session() as db:
        rows = await db.execute(
            select(
                Document.id, Document.run, Document.active_batch_id, Document.progress,
                Document.chunks_initialized, Document.chunk_policy_pending,
                config.doc_type, File.file_name, File.file_key,
            )
            .select_from(Document)
            .join(Knowledge, Knowledge.id == Document.kb_id)
            .join(DocumentParserConfig, config.document_id == Document.id)
            .outerjoin(File, and_(
                File.id == Document.file_id, File.kb_id == kb_id,
                File.file_role == FILE_ROLE_SOURCE, File.file_ext != "folder",
            ))
            .where(
                Knowledge.workspace_id == principal.workspace_id,
                Knowledge.status != 2,
                Document.kb_id == kb_id,
                Document.id.in_(document_ids),
                Document.chunks_delete_requested_at.is_(None),
            )
        )
        documents = {row.id: row for row in rows}

    failures: dict[UUID, str] = {}
    pending: list[ParseDocumentSnapshot] = []
    for document_id in document_ids:
        row = documents.get(document_id)
        if row is None:
            failures[document_id] = "KB_DOCUMENT_UNAVAILABLE"
        elif row.doc_type == "qa":
            failures[document_id] = "KB_DOCUMENT_QA_RECHUNK_UNSUPPORTED"
        elif processing_busy(row.run, row.active_batch_id, row.progress):
            failures[document_id] = "KB_DOCUMENT_ALREADY_PROCESSING"
        elif row.file_name is None:
            failures[document_id] = "KB_FILE_NOT_FOUND"
        elif not row.file_key or not row.file_key.strip():
            failures[document_id] = "KB_FILE_STORAGE_KEY_MISSING"
        else:
            pending.append(ParseDocumentSnapshot(document_id, row.file_key, row.file_name))

    if not pending:
        return failures
    # Each publication independently claims Redis and registers an active batch under lock.
    limit = min(4, runtime.settings.kb_db_pool_size, runtime.settings.kb_redis_pool_size)
    initialized = frozenset(row.id for row in documents.values() if row.chunks_initialized)
    scope = DocumentBatchScope(kb_id, principal.workspace_id, initialized)
    for start in range(0, len(pending), limit):
        # 预查或前一组派发期间可能撤权。首组未发时整批拒绝，之后保留已派发结果。
        if not await can_continue():
            if start == 0:
                raise KnowledgeError.from_code("KB_HTTP_FORBIDDEN")
            for snapshot in pending[start:]:
                failures[snapshot.document_id] = "KB_HTTP_FORBIDDEN"
            break
        group = []
        for snapshot in pending[start:start + limit]:
            # 旧上传的首篇可能确定全库分块方式，后续文档需读取已提交的策略。
            if documents[snapshot.document_id].chunk_policy_pending:
                try:
                    await _confirm_policy(runtime, scope, snapshot.document_id)
                except KnowledgeError as exc:
                    failures[snapshot.document_id] = (
                        "KB_DOCUMENT_UNAVAILABLE" if exc.code == "KB_DOCUMENT_NOT_FOUND"
                        else exc.code
                    )
                    continue
            group.append(snapshot)
        results = await asyncio.gather(*(
            dispatch_processing_result(runtime, snapshot, scope) for snapshot in group
        ))
        for snapshot, result in zip(group, results, strict=True):
            failure = _dispatch_failure(result)
            if failure is not None:
                failures[snapshot.document_id] = failure
    return failures
