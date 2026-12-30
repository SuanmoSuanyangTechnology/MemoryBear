"""Internal perceptual memory routes."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request

from src.middleware.auth import MemoryPrincipal
from src.middleware.identity import require_memory_context
from src.modules.perceptual.handler import (
    CountApiResponse,
    LatestApiResponse,
    PerceptualMemoryHandler,
    TimelineApiResponse,
)
from src.permission_runtime import require_tenant_menu
from src.schemas.perceptual import PerceptualType

router = APIRouter(prefix="/memory/perceptual", tags=["Perceptual Memory"])
Context = Annotated[MemoryPrincipal, Depends(require_memory_context)]
_USER_MEMORY = Depends(
    require_tenant_menu("business.user_memory", resource_guard="current_workspace")
)


def _handler(request: Request) -> PerceptualMemoryHandler:
    return PerceptualMemoryHandler(request.app.state.runtime)


@router.get("/{end_user_id}/count", response_model=CountApiResponse, dependencies=[_USER_MEMORY])
async def count(
    request: Request,
    context: Context,
    end_user_id: str,
) -> CountApiResponse:
    return await _handler(request).count(context, end_user_id)


@router.get(
    "/{end_user_id}/timeline",
    response_model=TimelineApiResponse,
    dependencies=[_USER_MEMORY],
)
async def timeline(
    request: Request,
    context: Context,
    end_user_id: str,
    perceptual_type: Annotated[PerceptualType | None, Query(description="感知类型过滤")] = None,
    page: Annotated[int, Query(ge=1, description="页码")] = 1,
    pagesize: Annotated[int, Query(ge=1, le=100, description="每页大小")] = 10,
    start_time: Annotated[
        int | None, Query(ge=0, description="起始时间（毫秒 UTC，闭区间）")
    ] = None,
    end_time: Annotated[
        int | None, Query(ge=0, description="结束时间（毫秒 UTC，闭区间）")
    ] = None,
    keyword: Annotated[
        str | None,
        Query(description="关键词过滤，匹配文件名、摘要（summary）和内容关键词（keywords）"),
    ] = None,
) -> TimelineApiResponse:
    return await _handler(request).timeline(
        context,
        end_user_id,
        perceptual_type=perceptual_type,
        page=page,
        pagesize=pagesize,
        start_time=start_time,
        end_time=end_time,
        keyword=keyword,
    )


@router.get(
    "/{end_user_id}/last_visual",
    response_model=LatestApiResponse,
    dependencies=[_USER_MEMORY],
)
async def last_visual(
    request: Request,
    context: Context,
    end_user_id: str,
) -> LatestApiResponse:
    return await _handler(request).latest(context, end_user_id, PerceptualType.VISION)


@router.get(
    "/{end_user_id}/last_listen",
    response_model=LatestApiResponse,
    dependencies=[_USER_MEMORY],
)
async def last_listen(
    request: Request,
    context: Context,
    end_user_id: str,
) -> LatestApiResponse:
    return await _handler(request).latest(context, end_user_id, PerceptualType.AUDIO)


@router.get(
    "/{end_user_id}/last_text",
    response_model=LatestApiResponse,
    dependencies=[_USER_MEMORY],
)
async def last_text(
    request: Request,
    context: Context,
    end_user_id: str,
) -> LatestApiResponse:
    return await _handler(request).latest(context, end_user_id, PerceptualType.TEXT)
