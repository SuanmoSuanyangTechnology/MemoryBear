"""QA import records and Celery message dispatch copied from the legacy route."""

from __future__ import annotations

import logging
import uuid
from typing import TYPE_CHECKING

from error_core.codes import BizCode
from error_core.knowledge_upload import InvalidUploadFilename, validate_upload_filename
from sqlalchemy.ext.asyncio import AsyncSession

from ..api.dependencies import Principal
from ..errors import KnowledgeError
from ..repositories.parser_configuration import ParserConfigurationRepository
from ..tasks.dispatch import TaskDispatcher
from . import file as file_service
from .knowledge_file_storage import KnowledgeFileStorage

QA_EXTENSIONS = {".csv", ".xlsx", ".xls"}
logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from ..application.runtime import ProcessRuntime


def validate_qa_upload(
    filename: str,
    content: bytes,
    *,
    require_non_empty: bool = True,
) -> str:
    try:
        suffix = validate_upload_filename(filename)
    except InvalidUploadFilename:
        raise KnowledgeError.from_code(
            "KB_VALIDATION_ERROR", response_code=BizCode.INVALID_PARAMETER
        ) from None
    return _validate_qa_content(suffix, content, require_non_empty=require_non_empty)


def _validate_qa_content(suffix: str, content: bytes, *, require_non_empty: bool) -> str:
    if suffix not in QA_EXTENSIONS:
        raise KnowledgeError.from_code(
            "KB_QA_IMPORT_FILE_TYPE_UNSUPPORTED",
        )
    if require_non_empty and not content:
        raise KnowledgeError.from_code("KB_QA_IMPORT_FILE_EMPTY")
    return suffix


async def dispatch_qa_import(
    runtime: ProcessRuntime,
    dispatcher: TaskDispatcher,
    kb_id: uuid.UUID,
    document_id: uuid.UUID,
    filename: str,
    content: bytes | None = None,
    *,
    file_key: str | None = None,
    connect_before_publish: bool = False,
) -> str:
    return await dispatcher.send(
        "app.core.rag.tasks.import_qa_chunks",
        args=[str(kb_id), str(document_id), filename],
        kwargs={"file_key": file_key} if file_key is not None else {"contents": content},
        queue="qa_import",
        connect_before_publish=connect_before_publish or file_key is None,
    )


async def finalize_qa_upload(
    runtime: ProcessRuntime, kb_id: uuid.UUID, document_id: uuid.UUID,
) -> None:
    try:
        async with runtime.database.async_session() as db:
            await db.run_sync(
                lambda session: ParserConfigurationRepository(session).finalize_qa_upload(
                    kb_id, document_id,
                )
            )
            await db.commit()
    except Exception:
        # 队列已接收，不能向客户端报告上传失败或删除原件。有效分组仍可由 QA 文档推断。
        logger.exception("问答已投递，库级分组未固化 kb_id=%s document_id=%s", kb_id, document_id)


async def prepare_qa_import_resources(
    db: AsyncSession,
    storage: KnowledgeFileStorage,
    *,
    kb_id: uuid.UUID,
    parent_id: uuid.UUID | None,
    filename: str,
    content: bytes,
    content_type: str | None,
    principal: Principal,
) -> file_service.UploadPlan:
    try:
        suffix = validate_upload_filename(filename)
    except InvalidUploadFilename:
        raise KnowledgeError.from_code("KB_VALIDATION_ERROR", response_code=BizCode.INVALID_PARAMETER) from None
    _validate_qa_content(suffix, content, require_non_empty=True)
    return await file_service.upload_content(
        db,
        storage,
        kb_id=kb_id,
        parent_id=parent_id or kb_id,
        file_name=filename,
        file_ext=suffix,
        content=content,
        content_type=content_type,
        principal=principal,
        inherit_parser_config=False,
        parser_id="qa",
        parser_config={"doc_type": "qa", "auto_questions": 0},
        record_fingerprint=True,
        defer_qa=True,
    )


__all__ = [
    "dispatch_qa_import",
    "finalize_qa_upload",
    "prepare_qa_import_resources",
    "validate_qa_upload",
]
