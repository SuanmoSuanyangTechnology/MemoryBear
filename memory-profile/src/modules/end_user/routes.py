"""End-user callbacks and the API-key privacy mode endpoint."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Request

from src.common.external_api import external_api
from src.common.responses import ApiResponse
from src.middleware.auth import MemoryPrincipal
from src.middleware.identity import require_memory_context
from src.modules.end_user.handler import EndUserHandler
from src.modules.end_user.schemas import (
    DomainInfoBody,
    InfoUpdateBody,
    PrivacyModeBody,
    PrivacyModeData,
)

router = APIRouter(prefix="/end-user", tags=["End User"])
Context = Annotated[MemoryPrincipal, Depends(require_memory_context)]

ObjectResponse = ApiResponse[dict]


def _handler(request: Request) -> EndUserHandler:
    return EndUserHandler(request.app.state.runtime)


@router.post(
    "/domain-profile",
    response_model=ObjectResponse,
    summary="End user's assembled domain_specific_info",
)
async def end_user_domain_profile(
    request: Request,
    context: Context,
    body: DomainInfoBody = Body(...),  # noqa: B008
) -> ObjectResponse:
    return await _handler(request).domain_info(context, body)


@router.post(
    "/info-update",
    response_model=ObjectResponse,
    summary="Update an end user's info and sync the memory-side effect",
)
async def end_user_info_update(
    request: Request,
    context: Context,
    body: InfoUpdateBody = Body(...),  # noqa: B008
) -> ObjectResponse:
    return await _handler(request).info_update(context, body)


@router.put(
    "/{end_user_id}/privacy-mode",
    response_model=ApiResponse[PrivacyModeData],
    summary="Set an end user's memory privacy mode",
)
@external_api
async def set_privacy_mode(
    request: Request,
    context: Context,
    end_user_id: UUID,
    body: PrivacyModeBody,
) -> ApiResponse[PrivacyModeData]:
    return await _handler(request).set_privacy_mode(context, end_user_id, body.is_privacy_mode)


@router.get(
    "/{end_user_id}/privacy-mode",
    response_model=ApiResponse[PrivacyModeData],
    summary="Get an end user's memory privacy mode",
)
@external_api
async def get_privacy_mode(
    request: Request,
    context: Context,
    end_user_id: UUID,
) -> ApiResponse[PrivacyModeData]:
    return await _handler(request).get_privacy_mode(context, end_user_id)


__all__ = ["router"]
