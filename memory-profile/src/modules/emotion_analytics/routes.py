"""HTTP parameter bindings for emotion analytics.

The same handlers serve two faces. The management face is mounted at
``/api/memory/emotion-memory`` and reports the hierarchical taxonomy; the public
V1 face keeps the legacy ten buckets. The face is fixed by the router the request
matched, never by a request value, so a caller cannot switch denominators.
"""

from __future__ import annotations

import logging
from datetime import UTC, date
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, Header, Query, Request
from mem_permission.enforcement import exempt

from src.common.errors import BizCode, ProfileError
from src.common.external_api import external_api
from src.common.responses import ApiResponse
from src.i18n import get_request_language
from src.middleware.auth import MemoryPrincipal
from src.middleware.identity import require_memory_context
from src.modules.emotion_analytics.handler import EmotionAnalyticsHandler
from src.modules.emotion_analytics.schemas import (
    AdminEmotionTagsRequest,
    EmotionHealthRequest,
    EmotionSuggestionsRequest,
    EmotionSyncRequest,
    EmotionTagsRequest,
    EmotionWordcloudRequest,
    GenerateSuggestionsRequest,
)
from src.permission_runtime import require_api_key_workspace_member, require_tenant_menu
from src.schemas.emotion_analytics import (
    AdminEmotionTagsData,
    EmotionHealthData,
    EmotionOverviewData,
    EmotionTagsData,
    EmotionTimelineData,
    EmotionWordcloudData,
)
from src.schemas.operations import EmotionSuggestionsResult
from src.services.emotion_calculations import Surface

logger = logging.getLogger(__name__)
Context = Annotated[MemoryPrincipal, Depends(require_memory_context)]
ObjectResponse = ApiResponse[dict[str, Any]]


def _handler(request: Request) -> EmotionAnalyticsHandler:
    return EmotionAnalyticsHandler(request.app.state.runtime)


def build_router(prefix: str, surface: Surface) -> APIRouter:
    """Build one face of the module; ``surface`` decides codes, names and denominators."""
    router = APIRouter(prefix=prefix, tags=["Emotion Analysis"])
    mark_external = external_api if surface == "v1" else (lambda endpoint: endpoint)
    api_key_workspace_member_dependencies = (
        [Depends(require_api_key_workspace_member)] if surface == "v1" else []
    )
    user_memory_dependencies = (
        [Depends(require_tenant_menu("business.user_memory", resource_guard="current_workspace"))]
        if surface == "admin" else []
    )

    if surface == "admin":

        @router.post(
            "/tags",
            response_model=ApiResponse[AdminEmotionTagsData],
            dependencies=user_memory_dependencies,
        )
        async def tags_admin(request: Request, context: Context, body: AdminEmotionTagsRequest):
            return await _handler(request).read(
                "tags", context, body, get_request_language(request), surface
            )

    else:

        @router.post("/tags", response_model=ApiResponse[EmotionTagsData])
        @external_api
        async def tags(request: Request, context: Context, body: EmotionTagsRequest):
            return await _handler(request).read(
                "tags", context, body, get_request_language(request), surface
            )

    @router.post(
        "/wordcloud",
        response_model=ApiResponse[EmotionWordcloudData],
        dependencies=user_memory_dependencies,
    )
    @mark_external
    async def wordcloud(request: Request, context: Context, body: EmotionWordcloudRequest):
        return await _handler(request).read(
            "wordcloud", context, body, get_request_language(request), surface
        )

    @router.post(
        "/health",
        response_model=ApiResponse[EmotionHealthData],
        dependencies=user_memory_dependencies,
    )
    @mark_external
    async def health(request: Request, context: Context, body: EmotionHealthRequest):
        return await _handler(request).read(
            "health", context, body, get_request_language(request), surface
        )

    @router.post(
        "/suggestions",
        response_model=ObjectResponse,
        dependencies=user_memory_dependencies + api_key_workspace_member_dependencies,
    )
    @mark_external
    async def suggestions(request: Request, context: Context, body: EmotionSuggestionsRequest):
        return await _handler(request).read(
            "suggestions", context, body, get_request_language(request), surface
        )

    @router.get(
        "/query_emotion_overview",
        response_model=ApiResponse[EmotionOverviewData],
        dependencies=user_memory_dependencies,
    )
    @mark_external
    async def overview(
        request: Request,
        context: Context,
        end_user_id: str,
        timezone: str = Header(..., alias="X-Timezone"),
    ):
        return await _handler(request).daily(
            context,
            end_user_id,
            timezone,
            get_request_language(request),
            overview=True,
            surface=surface,
        )

    @router.get(
        "/query_emotion_timeline",
        response_model=ApiResponse[EmotionTimelineData],
        dependencies=user_memory_dependencies,
    )
    @mark_external
    async def timeline(
        request: Request,
        context: Context,
        end_user_id: str,
        timezone: str = Header(..., alias="X-Timezone"),
        start_date: date | None = None,
        end_date: date | None = None,
        sort: Literal["asc", "desc"] = "asc",
        page: int = Query(1, ge=1),
        pagesize: int = Query(5, ge=1, le=10000),
    ):
        return await _handler(request).daily(
            context,
            end_user_id,
            timezone,
            get_request_language(request),
            overview=False,
            page=page,
            pagesize=pagesize,
            sort=sort,
            start=start_date,
            end=end_date,
            surface=surface,
        )

    @router.post(
        "/generate_suggestions",
        response_model=ApiResponse[EmotionSuggestionsResult],
        dependencies=api_key_workspace_member_dependencies,
    )
    @mark_external
    async def generate_suggestions(
        request: Request, context: Context, body: GenerateSuggestionsRequest
    ):
        return await _handler(request).generate_suggestions(
            context, body, get_request_language(request)
        )

    @router.post("/sync", response_model=ObjectResponse)
    @exempt("情绪同步仅允许 API Key 调用，并校验终端用户所属空间")
    @mark_external
    async def sync(request: Request, context: Context, body: EmotionSyncRequest):
        if context.actor_kind != "apikey":
            raise ProfileError(BizCode.PERMISSION_DENIED, "此接口需要 API Key", status_code=403)
        service = _handler(request).service
        user = await service.users.resolve_in_workspace(body.end_user_id, context.workspace_id)
        if user is None:
            raise ProfileError(BizCode.USER_NOT_FOUND, "终端用户不存在或不可访问", status_code=404)
        try:
            count = await service.backfill.backfill(user.id, body.start_time, body.end_time)
        except Exception as exc:
            logger.exception(
                "情绪同步失败 user=%s window=[%s, %s)",
                user.id,
                body.start_time,
                body.end_time,
            )
            raise ProfileError(BizCode.INTERNAL_ERROR, "情绪明细同步失败", status_code=500) from exc
        def _utc(value) -> str:
            return value.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")

        return ApiResponse(
            data={
                "end_user_id": user.id,
                "total_dialogues": count,
                "start_time": _utc(body.start_time),
                "end_time": _utc(body.end_time),
            },
            msg="情绪明细同步成功",
        )

    return router


#: Mounted under the modules router's ``/internal/v1`` prefix (the public V1 face).
router = build_router("/memory/emotion-memory", "v1")
#: Mounted directly on the app; the gateway preserves this prefix (management face).
admin_router = build_router("/api/memory/emotion-memory", "admin")
