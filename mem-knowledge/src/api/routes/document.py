"""Internal Document routes migrated from the legacy controller."""

from __future__ import annotations

import asyncio
import logging
import mimetypes
import uuid
from typing import Annotated, Any, cast
from urllib.parse import quote

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import WrapValidator

from ...application.runtime import ProcessRuntime
from ...errors import KnowledgeError
from ...infrastructure.streaming import ClosingStreamingResponse
from ...services import document as document_service
from ...services import file as file_service
from ...services.knowledge_file_storage import KnowledgeFileStorage
from ...services.knowledge_metadata import KnowledgeMetadataService
from ...tasks.dispatch import TaskDispatcher
from ..dependencies import (
    Principal,
    get_optional_principal,
    get_principal,
    get_runtime,
    get_source,
    is_manager_request,
)
from ..query_validation import localized_query_validation
from ..permission_dependencies import (
    KNOWLEDGE_READ,
    require_knowledge_action,
    require_knowledge_optional_download,
)
from ..schemas.chunk import KnowledgeRetrievalSource
from ..schemas.common import SERVICE_UNAVAILABLE_RESPONSE, SuccessEnvelope, success
from ..schemas.document import DocumentCreate, DocumentUpdate
from ..schemas.knowledge_metadata import (
    BatchUpdateMetadataRequest,
    DocumentMetadataDeleteRequest,
    DocumentMetadataUpdateRequest,
)

router = APIRouter(
    prefix="/documents",
    tags=["documents"],
    dependencies=[Depends(get_principal)],
)
# The citation download is public by contract (capability URL), so it cannot
# ride the router-level principal dependency above.
download_router = APIRouter(prefix="/documents", tags=["documents"])
logger = logging.getLogger(__name__)


def _success(
    _request: Request,
    data: Any = None,
    msg: str = "OK",
) -> dict[str, Any]:
    return success(data=data, msg=msg)


async def _require_document(
    db: Any,
    document_id: uuid.UUID,
    principal: Principal,
) -> None:
    if await document_service.get_document(db, document_id, principal) is None:
        raise document_service._not_found()


@router.get(
    "/{kb_id}/documents",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def get_documents(
    request: Request,
    kb_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    parent_id: Annotated[uuid.UUID | None, Query()] = None,
    page: Annotated[int, Query(gt=0)] = 1,
    pagesize: Annotated[int, Query(gt=0, le=100)] = 20,
    orderby: Annotated[str | None, Query()] = None,
    desc: Annotated[bool, Query()] = False,
    keywords: Annotated[str | None, Query()] = None,
    document_ids: Annotated[str | None, Query()] = None,
    include_wiki_count: Annotated[bool, WrapValidator(localized_query_validation)] = False,
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        total, items = await document_service.list_documents(
            db,
            kb_id,
            principal,
            parent_id=parent_id,
            page=page,
            pagesize=pagesize,
            orderby=orderby,
            desc=desc,
            keywords=keywords,
            document_ids=document_ids,
            include_wiki_count=include_wiki_count and is_manager_request(request),
        )
    return _success(
        request,
        {
            "items": items,
            "page": {
                "page": page,
                "pagesize": pagesize,
                "total": total,
                "has_next": page * pagesize < total,
            },
        },
        "Query of document list succeeded",
    )


@router.post(
    "/document",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(require_knowledge_action("upload"))],
)
async def create_document(
    request: Request,
    create_data: DocumentCreate,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        document = await document_service.create_document(db, create_data, principal)
        data = document_service.document_to_data(document)
    return _success(
        request,
        data,
        "Document creation successful",
    )


@router.get(
    "/{document_id}",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def get_document(
    request: Request,
    document_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        document = await document_service.get_document(db, document_id, principal)
        if document is None:
            raise document_service._not_found()
        data = document_service.document_to_data(document)
    return _success(
        request,
        data,
        "Successfully obtained document information",
    )


@router.put(
    "/{document_id}",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(require_knowledge_action("save_config"))],
)
async def update_document(
    request: Request,
    document_id: uuid.UUID,
    update_data: DocumentUpdate,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        plan = await document_service.prepare_document_update(
            db,
            document_id,
            update_data,
            principal,
        )
    if plan.status_changed:
        await document_service.change_document_status(
            await runtime.elasticsearch.client(),
            plan.knowledge_id,
            plan.document_id,
            plan.update_fields["status"],
        )
    async with runtime.database.async_session() as db:
        document, wiki_pages, wiki_delivery, graph_config = (
            await document_service.apply_document_update(db, plan, principal)
        )
        data = document_service.document_to_data(document)
    from ...services.wiki.execution import publish_map, publish_pages

    await asyncio.to_thread(publish_pages, runtime, plan.knowledge_id, wiki_pages)
    await asyncio.to_thread(publish_map, runtime, wiki_delivery)
    if plan.status_changed:
        await document_service.dispatch_document_graph_sync(
            TaskDispatcher(runtime=runtime),
            plan.knowledge_id,
            plan.document_id,
            graph_config,
            dispatch_legacy=False,
        )
    return _success(
        request,
        data,
        "Document information updated successfully",
    )


@router.delete(
    "/{document_id}",
    response_model=SuccessEnvelope[None],
    responses=SERVICE_UNAVAILABLE_RESPONSE,
    dependencies=[Depends(require_knowledge_action("delete"))],
)
async def delete_document(
    request: Request,
    document_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[None]:
    async with runtime.database.async_session() as db:
        snapshot = await document_service.prepare_document_deletion(
            db,
            document_id,
            principal,
        )
    redis = await runtime.redis.client()
    search = await runtime.elasticsearch.client()

    async def delete_search() -> None:
        await document_service.delete_document_search_data(
            search,
            snapshot.knowledge_id,
            snapshot.document_id,
        )

    async def refresh_assets() -> document_service.DocumentDeletionSnapshot:
        async with runtime.database.async_session() as db:
            return await document_service.prepare_document_deletion(db, document_id, principal)

    async def delete_records(final_snapshot: document_service.DocumentDeletionSnapshot) -> None:
        async with runtime.database.async_session() as db:
            wiki_pages = await document_service.delete_document_records(db, final_snapshot)
        from ...services.wiki.execution import publish_pages

        try:
            await asyncio.to_thread(publish_pages, runtime, final_snapshot.knowledge_id, wiki_pages)
        except Exception as exc:
            logger.error(
                "Document deleted; Wiki cleanup dispatch failed kb_id=%s page_ids=%s error_type=%s",
                final_snapshot.knowledge_id, wiki_pages, type(exc).__name__,
            )

    await document_service.delete_document_resources(
        snapshot,
        redis=redis,
        dispatcher=TaskDispatcher(runtime=runtime),
        storage=KnowledgeFileStorage(runtime.storage),
        delete_search=delete_search,
        delete_records=delete_records,
        refresh_assets=refresh_assets,
    )
    return _success(
        request,
        msg="The document has been successfully deleted",
    )


@router.post(
    "/{document_id}/chunks",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(require_knowledge_action("reparse"))],
)
async def parse_documents(
    request: Request,
    document_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        document = await document_service.get_document(db, document_id, principal)
        if document is None:
            raise document_service._not_found()
        file = await file_service.get_file(db, document.file_id, principal, document.kb_id)
        if file is None:
            raise file_service._not_found()
        if not file.file_key:
            raise file_service._not_found("KB_FILE_STORAGE_KEY_MISSING")
        snapshot = document_service.ParseDocumentSnapshot(
            document_id=document.id,
            file_key=file.file_key,
            file_name=file.file_name,
            qa_knowledge_id=(
                cast(uuid.UUID, document.kb_id)
                if document_service.document_configuration(document).doc_type == "qa" else None
            ),
        )
    result = await document_service.claim_and_dispatch_parse(
        runtime,
        TaskDispatcher(runtime=runtime),
        snapshot,
    )
    return _success(
        request,
        {"task_id": result.legacy_task_id},
        (
            "Task accepted. The document is being processed in the background."
            if result.dispatched
            else "Document is already being parsed."
        ),
    )


@router.post(
    "/metadata/batch",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(require_knowledge_action("configure"))],
)
async def batch_update_document_metadata(
    request: Request,
    data: BatchUpdateMetadataRequest,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        for item in data.items:
            await _require_document(db, item.document_id, principal)
        result = await KnowledgeMetadataService.batch_update_document_metadata_async(
            db,
            [
                {"document_id": item.document_id, "metadata": item.metadata}
                for item in data.items
            ],
            principal.tenant_id,
            principal.actor_id,
        )
    return _success(request, result, "批量更新完成")


@router.put(
    "/{document_id}/metadata",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(require_knowledge_action("configure"))],
)
async def update_document_metadata(
    request: Request,
    document_id: uuid.UUID,
    data: DocumentMetadataUpdateRequest,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        await _require_document(db, document_id, principal)
        result = await KnowledgeMetadataService.update_document_metadata_async(
            db,
            document_id,
            data.metadata,
            principal.tenant_id,
            principal.actor_id,
        )
    return _success(request, result, "文档元数据更新成功")


@router.get(
    "/{document_id}/metadata",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def get_document_metadata(
    request: Request,
    document_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        await _require_document(db, document_id, principal)
        result = await KnowledgeMetadataService.get_document_metadata_async(db, document_id)
    return _success(request, result, "获取文档元数据成功")


@router.post(
    "/{document_id}/metadata",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(require_knowledge_action("configure"))],
)
async def delete_document_metadata(
    request: Request,
    document_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    data: Annotated[DocumentMetadataDeleteRequest | None, Body()] = None,
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        await _require_document(db, document_id, principal)
        result = await KnowledgeMetadataService.delete_document_metadata_async(
            db,
            document_id,
            data.field_names if data else None,
        )
    return _success(request, result, "文档元数据删除成功")


@download_router.get(
    "/{document_id}/download",
    dependencies=[Depends(require_knowledge_optional_download)],
)
async def download_document(
    document_id: uuid.UUID,
    principal: Annotated[Principal | None, Depends(get_optional_principal)],
    source: Annotated[KnowledgeRetrievalSource, Depends(get_source)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> StreamingResponse:
    """Stream the original file behind a document.

    Anonymous by contract: the app citation download is a capability URL, so a
    principal-less caller must assert a trusted business source (same rule as
    the public single-file download). A principal-bearing caller scopes the
    lookup to its workspace.
    """

    workspace_id = None
    if principal is None:
        if source not in {
            KnowledgeRetrievalSource.EXTERNAL_API,
            KnowledgeRetrievalSource.MANAGER_API,
        }:
            raise KnowledgeError.from_code("KB_PRINCIPAL_INVALID")
    else:
        workspace_id = principal.workspace_id
    async with runtime.database.async_session() as db:
        snapshot = await file_service.get_document_file_snapshot(
            db, document_id, workspace_id=workspace_id
        )
    media_type = mimetypes.guess_type(snapshot.file_name)[0] or "application/octet-stream"
    return ClosingStreamingResponse(
        KnowledgeFileStorage(runtime.storage).download_stream(snapshot.file_key),
        media_type=media_type,
        headers={
            "Content-Disposition": (
                f"attachment; filename*=UTF-8''{quote(snapshot.file_name)}"
            )
        },
    )


__all__ = ["download_router", "router"]
