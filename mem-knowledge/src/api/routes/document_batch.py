"""Manager-only document operations scoped to an owned knowledge base."""

from typing import Annotated, Any
from uuid import UUID

from error_core.messages import code_catalog
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from ...application.runtime import ProcessRuntime
from ...errors import KnowledgeError
from ...errors.i18n import translate_legacy
from ...permission_runtime import get_permission_db, get_permission_user
from ...repositories.document import DocumentBatchScope
from ...services import document_v1
from ...services.chunk_document_deletion import request_deletions
from ...services.document_batch_move import move_documents
from ...services.document_batch_rechunk import rechunk_documents
from ..dependencies import Principal, get_runtime, manager_principal
from ..error_handlers import request_locale
from ..permission_dependencies import require_knowledge_action
from ..schemas.common import SuccessEnvelope, success
from ..schemas.document_batch import DocumentBatch, DocumentBatchResult, DocumentMoveBatch
from .knowledge_v1 import check_query

router = APIRouter(prefix="/knowledges/v1/{kb_id}/documents/batch", tags=["document-v1"])
_require_delete = require_knowledge_action("delete")
_require_move = require_knowledge_action("save_config")
_require_reparse = require_knowledge_action("reparse")


def _result(request: Request, ids: list[UUID], errors: dict[UUID, str]) -> dict[str, Any]:
    locale = request_locale(request)
    catalog = code_catalog(locale)
    failures = [
        {
            "document_id": doc_id,
            "code": code,
            "message": catalog.get(code) or translate_legacy(code, locale),
        }
        for doc_id in ids if (code := errors.get(doc_id)) is not None
    ]
    return success({
        "success_count": len(ids) - len(failures),
        "failure_count": len(failures),
        "failures": failures,
    })


@router.post(
    "/delete",
    response_model=SuccessEnvelope[DocumentBatchResult],
    dependencies=[Depends(_require_delete)],
)
async def delete_batch(
    request: Request, kb_id: UUID, body: DocumentBatch,
    principal: Annotated[Principal, Depends(manager_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> dict[str, Any]:
    check_query(request, set())
    async with runtime.database.async_session() as db:
        await document_v1.require_workspace(db, principal)
        scope = DocumentBatchScope(kb_id, principal.workspace_id)
        if await db.scalar(scope.library_query(for_write=True)) is None:
            raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND")
        errors = await db.run_sync(request_deletions, kb_id, body.document_ids)
        if await db.scalar(scope.library_query()) is None:
            raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND")
        identity = await get_permission_user(principal, db)
        await _require_delete(request, current_identity=identity, db=db)
        await db.commit()
    return _result(request, body.document_ids, errors)


@router.post(
    "/move",
    response_model=SuccessEnvelope[DocumentBatchResult],
    dependencies=[Depends(_require_move)],
)
async def move_batch(
    request: Request, kb_id: UUID, body: DocumentMoveBatch,
    principal: Annotated[Principal, Depends(manager_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> dict[str, Any]:
    check_query(request, set())
    async with runtime.database.async_session() as db:
        await document_v1.require_workspace(db, principal)
        scope = DocumentBatchScope(kb_id, principal.workspace_id)
        errors = await move_documents(db, scope, body.document_ids, body.parent_id)
        identity = await get_permission_user(principal, db)
        await _require_move(request, current_identity=identity, db=db)
        await db.commit()
    return _result(request, body.document_ids, errors)


@router.post(
    "/rechunk",
    response_model=SuccessEnvelope[DocumentBatchResult],
    dependencies=[Depends(_require_reparse)],
)
async def rechunk_batch(
    request: Request, kb_id: UUID, body: DocumentBatch,
    principal: Annotated[Principal, Depends(manager_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    permission_db: Annotated[AsyncSession, Depends(get_permission_db)],
) -> dict[str, Any]:
    check_query(request, set())
    async with runtime.database.async_session() as db:
        await document_v1.require_workspace(db, principal)
        scope = DocumentBatchScope(kb_id, principal.workspace_id)
        if await db.scalar(scope.library_query()) is None:
            raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND")

    async def can_continue() -> bool:
        try:
            identity = await get_permission_user(principal, permission_db)
            await _require_reparse(request, current_identity=identity, db=permission_db)
        except HTTPException as exc:
            if exc.status_code not in {401, 403}:
                raise
            return False
        return True

    errors = await rechunk_documents(runtime, kb_id, body.document_ids, principal, can_continue)
    return _result(request, body.document_ids, errors)
