"""V1 document maintenance and explicit processing requests."""

from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Request

from ...application.runtime import ProcessRuntime
from ...errors import KnowledgeError
from ...services import document_v1 as service
from ..dependencies import Principal, get_principal, get_runtime, get_source, is_manager_request
from ..error_handlers import request_locale
from ..permission_dependencies import KNOWLEDGE_READ, require_knowledge_action
from ..schemas.common import SuccessEnvelope, success
from ..schemas.document_v1 import DocumentConfigurationPatch, DocumentStatusPatch, RechunkData
from .knowledge_v1 import check_query

router = APIRouter(
    prefix="/documents/v1",
    tags=["document-v1"],
    dependencies=[Depends(get_source)],
)


@router.get(
    "/{document_id}",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def get_document(
    request: Request,
    document_id: UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> dict[str, Any]:
    check_query(request, set())
    async with runtime.database.async_session() as db:
        document = await service.get_document(db, document_id, principal)
        data = await service.document_detail_data(
            db, document, principal,
            locale=request_locale(request), manager=is_manager_request(request),
        )
        return success(data)


@router.patch(
    "/{document_id}",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(require_knowledge_action("save_config"))],
)
async def patch_document_configuration(
    request: Request,
    document_id: UUID,
    body: DocumentConfigurationPatch | DocumentStatusPatch,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> dict[str, Any]:
    """单独修改文档启停状态或处理配置，重新分块由调用方另行发起。"""
    if not is_manager_request(request):
        raise KnowledgeError.from_code("KB_ROUTE_NOT_FOUND", status_code=404)
    check_query(request, set())
    if isinstance(body, DocumentStatusPatch):
        return success(
            await service.patch_document_status(
                runtime, document_id, body.status, principal, request_locale(request),
            )
        )
    async with runtime.database.async_session() as db:
        document = await service.patch_document_configuration(
            db, document_id, body.processing_configuration, principal, runtime,
        )
        data = await service.document_detail_data(
            db, document, principal, locale=request_locale(request), manager=True,
        )
        await db.commit()
    return success(data)


@router.post(
    "/{document_id}/rechunk",
    response_model=SuccessEnvelope[RechunkData],
    response_model_exclude_none=True,
    dependencies=[Depends(require_knowledge_action("reparse"))],
)
async def rechunk_document(
    request: Request,
    document_id: UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> dict[str, Any]:
    check_query(request, set())
    async for chunk in request.stream():
        if chunk:
            raise KnowledgeError.from_code(
                "KB_VALIDATION_ERROR",
                status_code=422,
                diagnostic="body: not permitted",
            )
    async with runtime.database.async_session() as db:
        snapshot = await service.prepare_rechunk(db, document_id, principal)
    return success(
        {
            "document_id": str(document_id),
            "processing": await service.dispatch_processing(
                runtime, snapshot, request_locale(request)
            ),
        }
    )
