from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse

from src.common.external_api import external_api
from src.common.responses import ApiResponse
from src.middleware.auth import MemoryPrincipal
from src.middleware.identity import require_memory_context
from src.modules.episodic_memory.handler import EpisodicMemoryHandler
from src.modules.episodic_memory.schemas import (
    DetailsRequest,
    OverviewRequest,
    SummaryDetailsRequest,
    SummaryOverviewRequest,
)
from src.permission_runtime import require_tenant_menu
from src.schemas.episodic_memory import (
    DetailsData,
    OverviewData,
    SummaryDetailsData,
    SummaryOverviewData,
)

router = APIRouter(prefix="/memory/episodic-memory", tags=["Episodic Memory"])
admin_router = APIRouter(prefix="/api/memory/episodic-memory", tags=["Episodic Memory"])
Context = Annotated[MemoryPrincipal, Depends(require_memory_context)]
_USER_MEMORY = Depends(
    require_tenant_menu("business.user_memory", resource_guard="current_workspace")
)


def _handler(request: Request) -> EpisodicMemoryHandler:
    return EpisodicMemoryHandler(request.app.state.runtime)


@admin_router.post(
    "/overview", response_model=ApiResponse[OverviewData], dependencies=[_USER_MEMORY]
)
async def overview(
    request: Request, context: Context, body: OverviewRequest
) -> ApiResponse[OverviewData] | JSONResponse:
    return await _handler(request).overview(context, body)


@admin_router.post("/details", response_model=ApiResponse[DetailsData], dependencies=[_USER_MEMORY])
async def details(
    request: Request, context: Context, body: DetailsRequest
) -> ApiResponse[DetailsData] | JSONResponse:
    return await _handler(request).details(context, body)


@router.post(
    "/overview", response_model=ApiResponse[SummaryOverviewData], dependencies=[_USER_MEMORY]
)
@external_api
async def summary_overview(
    request: Request, context: Context, body: SummaryOverviewRequest
) -> ApiResponse[SummaryOverviewData] | JSONResponse:
    return await _handler(request).summary_overview(context, body)


@router.post(
    "/details", response_model=ApiResponse[SummaryDetailsData], dependencies=[_USER_MEMORY]
)
@external_api
async def summary_details(
    request: Request, context: Context, body: SummaryDetailsRequest
) -> ApiResponse[SummaryDetailsData] | JSONResponse:
    return await _handler(request).summary_details(context, body)
