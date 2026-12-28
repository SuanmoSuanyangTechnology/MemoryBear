"""Versioned knowledge management; registered before the legacy dynamic paths."""

from functools import partial
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from pydantic import WrapValidator

from ...application.runtime import ProcessRuntime
from ...errors import KnowledgeError
from ...parser_configuration.options import configuration_options
from ...processing.observations import supplement
from ...processing.query import append_states, document_trace
from ...repositories.reference import ReferenceRepository
from ...services import document as document_service
from ...services import document_v1 as document_v1_service
from ...services import knowledge as shared
from ...services import knowledge_v1 as service
from ..dependencies import (
    Principal,
    get_principal,
    get_runtime,
    get_source,
    is_manager_request,
    manager_principal,
    supports_qa_libraries,
)
from ..error_handlers import request_locale
from ..knowledge_capacity import check_workspace_capacity
from ..permission_dependencies import (
    KNOWLEDGE_READ,
    KNOWLEDGE_SELECTION,
    knowledge_update_guard,
    require_knowledge_action,
)
from ..query_validation import localized_query_validation
from ..schemas.chunk import KnowledgeRetrievalSource
from ..schemas.common import SuccessEnvelope, success
from ..schemas.knowledge import project_public_knowledge_data
from ..schemas.knowledge_v1 import KnowledgeCreate, KnowledgePatch, KnowledgeStatusPatch
from ..schemas.processing import DocumentTrace
from ..schemas.qa_entries import QA_DEFAULTS
from .knowledge import dispatch_knowledge_update

router = APIRouter(
    prefix="/knowledges/v1",
    tags=["knowledge-v1"],
    dependencies=[Depends(get_source)],
)


def knowledge_response(request: Request, data: dict[str, Any], msg: str = "OK") -> dict[str, Any]:
    if (request.headers.get("X-Source") or request.headers.get("X-KB-Source")) == "ex_api":
        if "items" in data:
            data = {
                **data,
                "items": [project_public_knowledge_data(item) for item in data["items"]],
            }
        else:
            data = project_public_knowledge_data(data)
    return success(data, msg=msg)


def check_query(request: Request, allowed: set[str]) -> None:
    if set(request.query_params) - allowed:
        raise KnowledgeError.from_code(
            "KB_VALIDATION_ERROR",
            status_code=422,
            diagnostic="query: unexpected parameter",
        )


@router.get(
    "/configuration-options",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def get_configuration_options(
    request: Request,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> dict[str, Any]:
    check_query(request, set())
    async with runtime.database.async_session() as db:
        workspace = await ReferenceRepository.get_workspace(db, principal.workspace_id)
        if workspace is None or workspace.tenant_id != principal.tenant_id:
            raise KnowledgeError.from_code("KB_WORKSPACE_NOT_FOUND")
        options = configuration_options(workspace)
        if supports_qa_libraries(request):
            options["qa_defaults"] = QA_DEFAULTS.model_dump()
        return success(options)


@router.get(
    "/folder-tree",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def get_folder_tree(
    request: Request,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    parent_id: UUID | None = None,
    keywords: str | None = None,
) -> dict[str, Any]:
    if not is_manager_request(request):
        raise KnowledgeError.from_code("KB_ROUTE_NOT_FOUND", status_code=404)
    check_query(request, {"parent_id", "keywords"})
    async with runtime.database.async_session() as db:
        return success(await service.folder_tree(db, principal, parent_id, keywords=keywords))


@router.get(
    "/selection",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_SELECTION)],
)
async def list_knowledge_selection(
    request: Request,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    parent_id: UUID | None = None,
    page: Annotated[int, Query(gt=0)] = 1,
    pagesize: Annotated[int, Query(gt=0, le=100)] = 20,
    orderby: str | None = None,
    desc: bool = False,
    keywords: str | None = None,
    kb_ids: str | None = None,
    status: Annotated[
        int | None,
        Query(ge=0, le=1, description="0: disabled, 1: enabled"),
        WrapValidator(localized_query_validation),
    ] = None,
) -> dict[str, Any]:
    """List association choices and restore saved IDs with legacy query semantics."""
    if not is_manager_request(request):
        raise KnowledgeError.from_code("KB_ROUTE_NOT_FOUND", status_code=404)
    async with runtime.database.async_session() as db:
        total, items = await shared.list_knowledges(
            db,
            principal,
            parent_id=parent_id,
            page=page,
            pagesize=pagesize,
            orderby=orderby,
            desc=desc,
            keywords=keywords,
            kb_ids=kb_ids,
            status=status,
            project=service.selection_to_data,
        )
        await service.add_qa_counts(db, items)
    return success({
        "items": items,
        "page": {
            "page": page,
            "pagesize": pagesize,
            "total": total,
            "hasnext": page * pagesize < total,
        },
    })


@router.get(
    "",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def list_knowledges(
    request: Request,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    parent_id: UUID | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    pagesize: Annotated[int, Query(ge=1, le=100)] = 20,
    orderby: str | None = None,
    desc: bool = True,
    keywords: str | None = None,
    kb_ids: str | None = None,
    status: Annotated[
        int | None,
        Query(ge=0, le=1, description="0: disabled, 1: enabled"),
        WrapValidator(localized_query_validation),
    ] = None,
    exclude_types: str | None = None,
    is_shared: bool = False,
) -> dict[str, Any]:
    check_query(request, {
        "parent_id", "page", "pagesize", "orderby", "desc", "keywords", "kb_ids", "is_shared",
        "status", "exclude_types",
    })
    async with runtime.database.async_session() as db:
        return knowledge_response(
            request,
            await service.list_knowledges(
                db,
                principal,
                parent_id=parent_id,
                page=page,
                pagesize=pagesize,
                orderby=orderby,
                desc=desc,
                keywords=keywords,
                kb_ids=kb_ids,
                status=status,
                exclude_types=exclude_types,
                allow_qa=supports_qa_libraries(request),
                is_shared=is_shared,
            ),
        )


@router.post(
    "",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(require_knowledge_action("create"))],
)
async def create_knowledge(
    request: Request,
    body: KnowledgeCreate,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> dict[str, Any]:
    check_query(request, set())
    if body.type == "qa" and not supports_qa_libraries(request):
        raise KnowledgeError.from_code("KB_ROUTE_NOT_FOUND", status_code=404)
    await check_workspace_capacity(request, runtime, principal)
    async with runtime.database.async_session() as db:
        owner = await service.create_knowledge(
            db, body.model_dump(exclude_unset=True), principal, runtime
        )
        return knowledge_response(
            request, (await service.project_knowledges(db, [owner]))[0]
        )


@router.get(
    "/{knowledge_id}",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def get_knowledge(
    request: Request,
    knowledge_id: UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> dict[str, Any]:
    check_query(request, set())
    async with runtime.database.async_session() as db:
        owner = await service.get_knowledge(db, knowledge_id, principal)
        if owner.is_qa and not supports_qa_libraries(request):
            raise KnowledgeError.from_code("KB_ROUTE_NOT_FOUND", status_code=404)
        return knowledge_response(
            request, (await service.project_knowledges(db, [owner]))[0]
        )


@router.get(
    "/{kb_id}/documents",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def list_documents(
    request: Request, kb_id: UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    source: Annotated[KnowledgeRetrievalSource, Depends(get_source)],
    parent_id: UUID | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    pagesize: Annotated[int, Query(ge=1, le=100)] = 20,
    orderby: str | None = None, desc: bool = False,
    keywords: str | None = None, document_ids: str | None = None,
    include_wiki_count: Annotated[bool, WrapValidator(localized_query_validation)] = False,
    file_types: str | None = None,
    parse_statuses: str | None = None,
    sources: str | None = None,
    created_at_start: Annotated[int | None, WrapValidator(localized_query_validation)] = None,
    created_at_end: Annotated[int | None, WrapValidator(localized_query_validation)] = None,
) -> dict[str, Any]:
    manager = source is KnowledgeRetrievalSource.MANAGER_API
    allowed = {
        "parent_id", "page", "pagesize", "orderby", "desc", "keywords", "document_ids",
        "include_wiki_count",
    }
    document_filters = {
        "file_types", "parse_statuses", "sources", "created_at_start", "created_at_end",
    }
    if manager or source is KnowledgeRetrievalSource.EXTERNAL_API:
        allowed.update(document_filters)
    check_query(request, allowed)
    async with runtime.database.async_session() as db:
        if document_filters.intersection(request.query_params):
            knowledge = await document_v1_service.require_owned_knowledge(db, kb_id, principal)
        else:
            knowledge = await document_v1_service.require_knowledge(db, kb_id, principal)
            if manager:
                await document_v1_service.require_workspace(db, principal)
        total, items = await document_service.list_documents(
            db, knowledge, principal, parent_id=parent_id, page=page, pagesize=pagesize,
            orderby=orderby, desc=desc, keywords=keywords, document_ids=document_ids,
            include_wiki_count=include_wiki_count and manager,
            file_types=file_types, parse_statuses=parse_statuses, sources=sources,
            created_at_start=created_at_start, created_at_end=created_at_end,
            project=partial(document_v1_service.document_to_data, locale=request_locale(request)),
        )
        if is_manager_request(request):
            await append_states(db, principal, kb_id, items)
        return success({
            "items": items,
            "page": {"page": page, "pagesize": pagesize, "total": total,
                     "hasnext": page * pagesize < total},
        })


@router.get(
    "/{kb_id}/documents/{document_id}/trace",
    response_model=SuccessEnvelope[DocumentTrace],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def get_document_trace(
    request: Request,
    kb_id: UUID,
    document_id: UUID,
    principal: Annotated[Principal, Depends(manager_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> dict[str, Any]:
    """读取当前文档最新解析轮次，不接受外部指定的 Trace ID。"""
    check_query(request, set())
    async with runtime.database.async_session() as db:
        await document_v1_service.require_knowledge(db, kb_id, principal)
        workspace = await ReferenceRepository.get_workspace(db, principal.workspace_id)
        if workspace is None or workspace.tenant_id != principal.tenant_id:
            raise KnowledgeError.from_code("KB_KNOWLEDGE_NOT_FOUND")
        document = await document_service.get_document(db, document_id, principal, kb_id)
        if document is None:
            raise KnowledgeError.from_code("KB_DOCUMENT_NOT_FOUND")
        result, trace_id = await document_trace(db, principal, kb_id, document_id)
    await supplement(runtime.document_telemetry, trace_id, result)
    return success(result)


@router.patch(
    "/{knowledge_id}",
    response_model=SuccessEnvelope[dict[str, Any]],
)
async def patch_knowledge(
    request: Request,
    knowledge_id: UUID,
    body: KnowledgePatch | KnowledgeStatusPatch,
    authorize_update: Annotated[Any, Depends(knowledge_update_guard(allow_share=False))],
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> dict[str, Any]:
    check_query(request, set())
    async with runtime.database.async_session() as db:
        owner = await service.get_knowledge(db, knowledge_id, principal)
        if owner.is_qa and not supports_qa_libraries(request):
            raise KnowledgeError.from_code("KB_ROUTE_NOT_FOUND", status_code=404)
        if isinstance(body, KnowledgeStatusPatch):
            await authorize_update()
            data = await service.update_status(db, knowledge_id, body.status, principal)
            return knowledge_response(request, data)
        if owner.is_qa:
            from ...services.qa import library

            await authorize_update()
            owner = await library.patch(
                db, owner, body.model_dump(exclude_unset=True), principal, runtime
            )
            return knowledge_response(request, (await service.project_knowledges(db, [owner]))[0])
        plan = await service.prepare_update(
            db,
            knowledge_id,
            body.model_dump(exclude_unset=True),
            principal,
            runtime,
        )
        await authorize_update(plan)
        outcome = await shared.apply_knowledge_update(
            db,
            plan,
            principal,
            max_folder_depth=runtime.settings.kb_knowledge_folder_max_depth,
            wiki_backfill_batch_size=runtime.settings.kb_wiki_backfill_batch_size,
        )
        owner = await service.get_knowledge(db, knowledge_id, principal)
        data = (await service.project_knowledges(db, [owner]))[0]
    message = await dispatch_knowledge_update(request, runtime, outcome)
    return knowledge_response(request, data, msg=message)
