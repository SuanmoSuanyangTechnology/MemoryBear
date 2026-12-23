"""Internal memory-configuration routes.

Paths and parameter placement mirror the monolith exactly, because the API proxy
forwards the caller's own path and query string unchanged. Endpoints the API-key
face can reach carry ``@external_api``; management-only endpoints do not.

All request bodies are declared with their Pydantic models; ``create_config``
keeps only ``config_name``/``config_desc`` and ignores every other field.
"""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Body, Depends, Query, Request
from fastapi.responses import JSONResponse

from src.common.external_api import external_api
from src.common.responses import ApiResponse
from src.middleware.auth import MemoryPrincipal
from mem_permission.enforcement import require_tenant_read
from src.middleware.identity import require_memory_context
from src.modules.memory_config.handler import MemoryConfigHandler
from src.permission_runtime import require_tenant_action, require_tenant_menu
from src.schemas.memory_config import (
    ActiveConfigResult,
    ConfidenceCalibrationData,
    ConfigCreateResult,
    ConfigSummaryData,
    ConfigUpdateResult,
    DeleteConfigResult,
    EmotionConfigData,
    ExtractedConfigData,
    ForgettingConfigData,
    PersonalityAnchorData,
    PredictionConfigData,
    PreferenceConfigData,
    ReflectionConfigData,
    ReflectionMutationData,
    SceneCommunityConfigData,
    SceneConfigData,
    SimpleSceneData,
    ValidateConfigResult,
    WorkspaceActiveConfigData,
)
from src.schemas.memory_config_requests import (
    CommunityPreviewBody,
    ConfidenceCalibrationUpdate,
    ConfigCreateBody,
    ConfigUpdateBody,
    EmotionUpdateBody,
    ExtractedUpdateBody,
    ForgettingUpdateBody,
    PersonalityAnchorUpdate,
    PredictionUpdateBody,
    PreferenceUpdateBody,
    ReflectionUpdateBody,
    SceneCommunityUpdateBody,
    SceneSplitDemoBody,
    SceneUpdateBody,
)
from src.schemas.retrieval_engine_config import (
    RetrievalEngineData,
    RetrievalEngineSettings,
    RetrievalEngineUpdate,
)
from src.schemas.scene_community import (
    CommunityPreviewCaseItem,
    CommunityPreviewResult,
)
from src.schemas.scene_demo import SceneSplitDemoResponse
from src.schemas.spatiotemporal_anchor_config import (
    SpatiotemporalAnchorData,
    SpatiotemporalAnchorUpdate,
)

# 记忆管理（business.memory）：全部路由先校验菜单权限，写操作再校验按钮；
# API Key 面（x-api-key-id）由公共包豁免菜单判定，只执行 current_workspace 守卫。
_MEMORY_MENU = Depends(
    require_tenant_menu("business.memory", resource_guard="current_workspace")
)
_CREATE_CONFIG = Depends(
    require_tenant_action(
        "business.memory", "create_config", resource_guard="current_workspace"
    )
)
_UPDATE_CONFIG = Depends(
    require_tenant_action(
        "business.memory", "update_config", resource_guard="current_workspace"
    )
)
_DELETE_CONFIG = Depends(
    require_tenant_action(
        "business.memory", "delete", resource_guard="current_workspace"
    )
)
_ACTIVE_CONFIG = Depends(
    require_tenant_action(
        "business.memory", "active_config", resource_guard="current_workspace"
    )
)
_DEBUG = Depends(
    require_tenant_action(
        "business.memory", "debug", resource_guard="current_workspace"
    )
)
router = APIRouter(prefix="/memory_config", tags=["Memory Config"])
community_router = APIRouter(prefix="/memory/configs/community", tags=["Memory Config"])
Context = Annotated[MemoryPrincipal, Depends(require_memory_context)]


def _handler(request: Request) -> MemoryConfigHandler:
    return MemoryConfigHandler(request.app.state.runtime)


_retrieval_engine_errors = {422: {"model": ApiResponse[dict]}, 503: {"model": ApiResponse[dict]}}


@router.get(
    "/read_config_retrieval_engine",
    response_model=ApiResponse[RetrievalEngineData],
    responses=_retrieval_engine_errors,
    dependencies=[_MEMORY_MENU],
)
@external_api
async def read_config_retrieval_engine(
    request: Request,
    context: Context,
    config_id: Annotated[UUID, Query()],
) -> ApiResponse[RetrievalEngineData] | JSONResponse:
    return await _handler(request).read_retrieval_engine(context, config_id, request)


@router.post(
    "/update_config_retrieval_engine",
    response_model=ApiResponse[RetrievalEngineSettings],
    responses=_retrieval_engine_errors,
    dependencies=[_UPDATE_CONFIG],
)
@external_api
async def update_config_retrieval_engine(
    request: Request,
    context: Context,
    body: RetrievalEngineUpdate,
) -> ApiResponse[RetrievalEngineSettings] | JSONResponse:
    return await _handler(request).update_retrieval_engine(context, body, request)


# ── Reads ────────────────────────────────────────────────────────────────────


@router.get(
    "/workspace_active_config",
    response_model=ApiResponse[WorkspaceActiveConfigData],
)
async def workspace_active_config(
    request: Request,
    context: Context,
) -> ApiResponse[WorkspaceActiveConfigData]:
    """The acting workspace's active configuration id.

    Service-to-service read (the application service resolves the config before
    a memory call), so it stays off the API-key contract. It deliberately
    carries no tenant menu permission: application-service calls it with the
    end user as the internal principal, which has no workspace member grant.
    """

    return await _handler(request).workspace_active_config(context, request)


@router.get(
    "/scenes/simple",
    response_model=ApiResponse[list[SimpleSceneData]],
    dependencies=[_MEMORY_MENU],
)
@external_api
async def list_simple_scenes(
    request: Request,
    context: Context,
) -> ApiResponse[list[SimpleSceneData]] | JSONResponse:
    return await _handler(request).list_simple_scenes(context, request)


@router.get(
    "/read_config_confidence_calibration",
    response_model=ApiResponse[ConfidenceCalibrationData],
)
@external_api
async def read_config_confidence_calibration(
    request: Request,
    context: Context,
    config_id: Annotated[UUID, Query()],
) -> ApiResponse[ConfidenceCalibrationData] | JSONResponse:
    return await _handler(request).read_confidence_calibration(context, config_id, request)


@router.get(
    "/read_config_spatiotemporal_anchor",
    response_model=ApiResponse[SpatiotemporalAnchorData],
    dependencies=[_MEMORY_MENU],
)
@external_api
async def read_config_spatiotemporal_anchor(
    request: Request,
    context: Context,
    config_id: Annotated[UUID, Query()],
) -> ApiResponse[SpatiotemporalAnchorData] | JSONResponse:
    return await _handler(request).read_spatiotemporal_anchor(context, config_id, request)


@router.get(
    "/read_config_personality_anchor",
    response_model=ApiResponse[PersonalityAnchorData],
    dependencies=[_MEMORY_MENU],
)
@external_api
async def read_config_personality_anchor(
    request: Request,
    context: Context,
    config_id: Annotated[UUID, Query()],
) -> ApiResponse[PersonalityAnchorData] | JSONResponse:
    return await _handler(request).read_personality_anchor(context, config_id, request)


@router.get(
    "/read_config_extracted",
    response_model=ApiResponse[ExtractedConfigData],
    dependencies=[_MEMORY_MENU],
)
@external_api
async def read_config_extracted(
    request: Request,
    context: Context,
    config_id: str = Query(..., description="config_id"),
) -> ApiResponse[ExtractedConfigData] | JSONResponse:
    return await _handler(request).read_extracted(context, config_id, request)


@router.get(
    "/read_config_forgetting",
    response_model=ApiResponse[ForgettingConfigData],
    dependencies=[_MEMORY_MENU],
)
@external_api
async def read_config_forgetting(
    request: Request,
    context: Context,
    config_id: str = Query(..., description="config_id"),
) -> ApiResponse[ForgettingConfigData] | JSONResponse:
    return await _handler(request).read_forgetting(context, config_id, request)


@router.get(
    "/read_config_emotion",
    response_model=ApiResponse[EmotionConfigData],
    dependencies=[_MEMORY_MENU],
)
@external_api
async def read_config_emotion(
    request: Request,
    context: Context,
    config_id: str = Query(..., description="config_id"),
) -> ApiResponse[EmotionConfigData] | JSONResponse:
    return await _handler(request).read_emotion(context, config_id, request)


@router.get(
    "/read_config_reflection",
    response_model=ApiResponse[ReflectionConfigData],
    dependencies=[_MEMORY_MENU],
)
@external_api
async def read_config_reflection(
    request: Request,
    context: Context,
    config_id: str = Query(..., description="config_id"),
) -> ApiResponse[ReflectionConfigData] | JSONResponse:
    return await _handler(request).read_reflection(context, config_id, request)


@router.get(
    "/read_config_scene",
    response_model=ApiResponse[SceneConfigData],
    dependencies=[_MEMORY_MENU],
)
@external_api
async def read_config_scene(
    request: Request,
    context: Context,
    config_id: str = Query(..., description="config_id"),
) -> ApiResponse[SceneConfigData] | JSONResponse:
    return await _handler(request).read_scene(context, config_id, request)


@router.get(
    "/read_config_scene_community",
    response_model=ApiResponse[SceneCommunityConfigData],
    dependencies=[_MEMORY_MENU],
)
@external_api
async def read_config_scene_community(
    request: Request,
    context: Context,
    config_id: str = Query(..., description="config_id"),
) -> ApiResponse[SceneCommunityConfigData] | JSONResponse:
    return await _handler(request).read_scene_community(context, config_id, request)


@router.get(
    "/read_all_config",
    response_model=ApiResponse[list[ConfigSummaryData]],
    dependencies=[Depends(require_tenant_read(
        ("business.memory", None, None),
        ("business.application", None, None),
        resource_guard="current_workspace",
    ))],
)
@external_api
async def read_all_config(
    request: Request,
    context: Context,
) -> ApiResponse[list[ConfigSummaryData]] | JSONResponse:
    return await _handler(request).read_all_config(context, request)


@router.get(
    "/read_config_preference",
    response_model=ApiResponse[PreferenceConfigData],
    dependencies=[_MEMORY_MENU],
)
@external_api
async def read_config_preference(
    request: Request,
    context: Context,
    config_id: Annotated[UUID, Query()],
) -> ApiResponse[PreferenceConfigData] | JSONResponse:
    return await _handler(request).read_preference(context, config_id, request)


@router.get(
    "/read_config_prediction",
    response_model=ApiResponse[PredictionConfigData],
    dependencies=[_MEMORY_MENU],
)
async def read_config_prediction(
    request: Request,
    context: Context,
    config_id: Annotated[UUID, Query()],
) -> ApiResponse[PredictionConfigData] | JSONResponse:
    """Management-only endpoint: not part of the API-key contract."""

    return await _handler(request).read_prediction(context, config_id, request)


# ── Writes ───────────────────────────────────────────────────────────────────


@router.post(
    "/update_config_confidence_calibration",
    response_model=ApiResponse[ConfidenceCalibrationData],
)
@external_api
async def update_config_confidence_calibration(
    request: Request,
    context: Context,
    body: ConfidenceCalibrationUpdate,
) -> ApiResponse[ConfidenceCalibrationData] | JSONResponse:
    return await _handler(request).update_confidence_calibration(context, body, request)


@router.post(
    "/update_config_spatiotemporal_anchor",
    response_model=ApiResponse[SpatiotemporalAnchorData],
    dependencies=[_UPDATE_CONFIG],
)
@external_api
async def update_config_spatiotemporal_anchor(
    request: Request,
    context: Context,
    body: SpatiotemporalAnchorUpdate,
) -> ApiResponse[SpatiotemporalAnchorData] | JSONResponse:
    return await _handler(request).update_spatiotemporal_anchor(context, body, request)


@router.post(
    "/update_config_personality_anchor",
    response_model=ApiResponse[PersonalityAnchorData],
    dependencies=[_UPDATE_CONFIG],
)
@external_api
async def update_config_personality_anchor(
    request: Request,
    context: Context,
    body: PersonalityAnchorUpdate = Body(...),  # noqa: B008
) -> ApiResponse[PersonalityAnchorData] | JSONResponse:
    return await _handler(request).update_personality_anchor(context, body, request)


@router.post(
    "/create_config",
    response_model=ApiResponse[ConfigCreateResult],
    dependencies=[_CREATE_CONFIG],
)
@external_api
async def create_config(
    request: Request,
    context: Context,
    body: ConfigCreateBody,
) -> ApiResponse[ConfigCreateResult] | JSONResponse:
    return await _handler(request).create_config(context, body, request)


# ``update_config*`` serve both faces through one internal route: the monolith's
# /api (user-JWT) face called POST and its /v1 (API-key) face called PUT. The
# method is therefore declared twice here, but the gateway's ``/v1/memory_config``
# API-key allowlist publishes PUT only (mirroring the monolith's v1 face and
# ``api/openapi-baseline.json``); POST stays on the JWT face.
@router.api_route(
    "/update_config",
    methods=["PUT", "POST"],
    response_model=ApiResponse[ConfigUpdateResult],
    dependencies=[_UPDATE_CONFIG],
)
@external_api
async def update_config(
    request: Request,
    context: Context,
    body: ConfigUpdateBody,
) -> ApiResponse[ConfigUpdateResult] | JSONResponse:
    return await _handler(request).update_config(context, body, request)


@router.api_route(
    "/update_config_extracted",
    methods=["PUT", "POST"],
    response_model=ApiResponse[ConfigUpdateResult],
    dependencies=[_UPDATE_CONFIG],
)
@external_api
async def update_config_extracted(
    request: Request,
    context: Context,
    body: ExtractedUpdateBody,
) -> ApiResponse[ConfigUpdateResult] | JSONResponse:
    return await _handler(request).update_config_extracted(context, body, request)


@router.api_route(
    "/update_config_forgetting",
    methods=["PUT", "POST"],
    response_model=ApiResponse[ForgettingConfigData],
    dependencies=[_UPDATE_CONFIG],
)
@external_api
async def update_config_forgetting(
    request: Request,
    context: Context,
    body: ForgettingUpdateBody,
) -> ApiResponse[ForgettingConfigData] | JSONResponse:
    return await _handler(request).update_config_forgetting(context, body, request)


@router.api_route(
    "/update_config_emotion",
    methods=["PUT", "POST"],
    response_model=ApiResponse[EmotionConfigData],
    dependencies=[_UPDATE_CONFIG],
)
@external_api
async def update_config_emotion(
    request: Request,
    context: Context,
    body: EmotionUpdateBody,
) -> ApiResponse[EmotionConfigData] | JSONResponse:
    return await _handler(request).update_config_emotion(context, body, request)


@router.put(
    "/update_config_reflection",
    response_model=ApiResponse[ReflectionMutationData],
    dependencies=[_UPDATE_CONFIG],
)
@router.post(
    "/update_config_reflection",
    response_model=ApiResponse[ReflectionMutationData],
    dependencies=[Depends(require_tenant_read(
        ("business.memory", None, "update_config"),
        ("business.memory", None, "debug"),
        resource_guard="current_workspace",
    ))],
)
@external_api
async def update_config_reflection(
    request: Request,
    context: Context,
    body: ReflectionUpdateBody,
) -> ApiResponse[ReflectionMutationData] | JSONResponse:
    return await _handler(request).update_config_reflection(context, body, request)


@router.delete(
    "/delete_config",
    response_model=ApiResponse[DeleteConfigResult],
    dependencies=[_DELETE_CONFIG],
)
@external_api
async def delete_config(
    request: Request,
    context: Context,
    config_id: str = Query(..., description="config_id"),
) -> ApiResponse[DeleteConfigResult] | JSONResponse:
    return await _handler(request).delete_config(context, config_id, request)


@router.api_route(
    "/update_config_scene",
    methods=["PUT", "POST"],
    response_model=ApiResponse[SceneConfigData],
    dependencies=[_UPDATE_CONFIG],
)
@external_api
async def update_config_scene(
    request: Request,
    context: Context,
    body: SceneUpdateBody,
) -> ApiResponse[SceneConfigData] | JSONResponse:
    return await _handler(request).update_config_scene(context, body, request)


@router.api_route(
    "/update_config_scene_community",
    methods=["PUT", "POST"],
    response_model=ApiResponse[SceneCommunityConfigData],
    dependencies=[_UPDATE_CONFIG],
)
@external_api
async def update_config_scene_community(
    request: Request,
    context: Context,
    body: SceneCommunityUpdateBody,
) -> ApiResponse[SceneCommunityConfigData] | JSONResponse:
    return await _handler(request).update_config_scene_community(context, body, request)


@router.api_route(
    "/update_config_preference",
    methods=["PUT", "POST"],
    response_model=ApiResponse[PreferenceConfigData],
    dependencies=[_UPDATE_CONFIG],
)
@external_api
async def update_config_preference(
    request: Request,
    context: Context,
    body: PreferenceUpdateBody,
) -> ApiResponse[PreferenceConfigData] | JSONResponse:
    return await _handler(request).update_config_preference(context, body, request)


# ── Management-only writes ───────────────────────────────────────────────────


@router.get(
    "/validate_active_config",
    response_model=ApiResponse[ValidateConfigResult],
    dependencies=[_MEMORY_MENU],
)
async def validate_active_config(
    request: Request,
    context: Context,
) -> ApiResponse[ValidateConfigResult] | JSONResponse:
    return await _handler(request).validate_active_config(context, request)


@router.post(
    "/update_config_prediction",
    response_model=ApiResponse[PredictionConfigData],
    dependencies=[_UPDATE_CONFIG],
)
async def update_config_prediction(
    request: Request,
    context: Context,
    body: PredictionUpdateBody = Body(...),  # noqa: B008
) -> ApiResponse[PredictionConfigData] | JSONResponse:
    return await _handler(request).update_config_prediction(context, body, request)


@router.post(
    "/active_config",
    response_model=ApiResponse[ActiveConfigResult],
    dependencies=[_ACTIVE_CONFIG],
)
async def active_config(
    request: Request,
    context: Context,
    config_id: Annotated[UUID, Body(embed=True)],
) -> ApiResponse[ActiveConfigResult] | JSONResponse:
    return await _handler(request).active_config(context, config_id, request)


@router.post(
    "/scene/split-demo",
    response_model=ApiResponse[SceneSplitDemoResponse],
    dependencies=[_DEBUG],
)
async def scene_split_demo(
    request: Request,
    context: Context,
    body: SceneSplitDemoBody = Body(...),  # noqa: B008
) -> ApiResponse[SceneSplitDemoResponse] | JSONResponse:
    return await _handler(request).scene_split_demo(context, body, request)


@community_router.get(
    "/preview-cases",
    response_model=ApiResponse[list[CommunityPreviewCaseItem]],
    dependencies=[_MEMORY_MENU],
)
async def read_scene_community_preview_cases(
    request: Request,
    context: Context,
) -> ApiResponse[list[CommunityPreviewCaseItem]] | JSONResponse:
    return await _handler(request).preview_cases(request)


@community_router.post(
    "/preview",
    response_model=ApiResponse[CommunityPreviewResult],
    dependencies=[_DEBUG],
)
async def preview_scene_community_config(
    request: Request,
    context: Context,
    body: CommunityPreviewBody = Body(...),  # noqa: B008
) -> ApiResponse[CommunityPreviewResult] | JSONResponse:
    return await _handler(request).preview(context, body, request)
