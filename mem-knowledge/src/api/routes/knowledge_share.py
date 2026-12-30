"""Internal KnowledgeShare routes migrated from the legacy controller."""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request

from ...application.runtime import ProcessRuntime
from ...services import knowledge_share as share_service
from ..dependencies import (
    Principal,
    get_principal,
    get_runtime,
    is_manager_request,
    manager_principal,
)
from ..permission_dependencies import KNOWLEDGE_READ, require_knowledge_action, require_share_status
from ..schemas.common import SuccessEnvelope, success
from ..schemas.knowledge_share import (
    KnowledgeShareCreate,
    KnowledgeShareRequest,
    KnowledgeShareResult,
    KnowledgeShareStatusPatch,
)
from .knowledge_v1 import check_query

router = APIRouter(
    prefix="/knowledgeshares",
    tags=["knowledgeshares"],
    dependencies=[Depends(get_principal)],
)


def _success(
    _request: Request,
    data: Any = None,
    msg: str = "OK",
) -> dict[str, Any]:
    return success(data=data, msg=msg)


@router.get(
    "/{kb_id}/knowledgeshares",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def get_knowledgeshares(
    request: Request,
    kb_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
    page: Annotated[int, Query(gt=0)] = 1,
    pagesize: Annotated[int, Query(gt=0, le=100)] = 20,
    orderby: Annotated[str | None, Query()] = None,
    desc: Annotated[bool, Query()] = False,
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        total, items = await share_service.list_shares(
            db,
            kb_id,
            principal,
            page=page,
            pagesize=pagesize,
            orderby=orderby,
            desc=desc,
            allow_qa=is_manager_request(request),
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
        "Query of knowledge base sharing list successful",
    )


@router.post(
    "/knowledgeshare",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(require_knowledge_action("share"))],
)
async def create_knowledgeshare(
    request: Request,
    create_data: KnowledgeShareCreate,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        data = await share_service.create_share(
            db, create_data, principal, allow_qa=is_manager_request(request)
        )
    return _success(
        request,
        data,
        "The knowledge base sharing has been successfully created",
    )


@router.patch("/{target_kb_id}/status", response_model=SuccessEnvelope[dict[str, Any]])
async def patch_share_status(
    request: Request,
    target_kb_id: uuid.UUID,
    principal: Annotated[Principal, Depends(manager_principal)],
    body: Annotated[KnowledgeShareStatusPatch, Depends(require_share_status)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> dict[str, Any]:
    check_query(request, set())
    async with runtime.database.async_session() as db:
        await share_service.update_share_status(db, target_kb_id, body.status, principal)
    return success({"target_kb_id": str(target_kb_id), "status": body.status})


@router.get(
    "/{knowledgeshare_id}",
    response_model=SuccessEnvelope[dict[str, Any]],
    dependencies=[Depends(KNOWLEDGE_READ)],
)
async def get_knowledgeshare(
    request: Request,
    knowledgeshare_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[dict[str, Any]]:
    async with runtime.database.async_session() as db:
        share = await share_service.get_share(
            db, knowledgeshare_id, principal, allow_qa=is_manager_request(request)
        )
        if share is None:
            raise share_service._not_found("KB_KNOWLEDGE_SHARE_NOT_FOUND")
        data = await share_service.share_to_data(db, share)
    return _success(
        request,
        data,
        "Successfully obtained knowledge base sharing information",
    )


@router.delete(
    "/{knowledgeshare_id}",
    response_model=SuccessEnvelope[None],
    dependencies=[Depends(require_knowledge_action("unshare"))],
)
async def delete_knowledgeshare(
    request: Request,
    knowledgeshare_id: uuid.UUID,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> SuccessEnvelope[None]:
    async with runtime.database.async_session() as db:
        await share_service.delete_share(
            db, knowledgeshare_id, principal, allow_qa=is_manager_request(request)
        )
    return _success(
        request,
        msg="The knowledge base sharing has been successfully deleted",
    )


@router.post(
    "/share",
    response_model=SuccessEnvelope[KnowledgeShareResult],
    dependencies=[Depends(require_knowledge_action("share"))],
)
async def create_or_reuse_knowledgeshare(
    request: Request,
    create_data: KnowledgeShareRequest,
    principal: Annotated[Principal, Depends(get_principal)],
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> dict[str, Any]:
    async with runtime.database.async_session() as db:
        data = await share_service.create_or_reuse_share(
            db,
            create_data,
            principal,
            allow_qa=is_manager_request(request),
        )
    return success(data=data)
