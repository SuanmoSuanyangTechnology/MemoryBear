"""Internal API router composition."""

from fastapi import APIRouter

from .routes.billing import router as billing_router
from .routes.health import router as health_router
from .routes.invoke import router as invoke_router
from .routes.metrics import router as metrics_router
from .routes.model_supply import (
    platform_router as model_supply_platform_router,
)
from .routes.model_supply import (
    pricing_router,
    workspace_default_router,
)
from .routes.models import router as models_router
from .routes.platform_channels import router as platform_channels_router
from .routes.platform_models import router as platform_models_router
from .routes.speech import router as speech_router
from .routes.workspace_model_options import router as workspace_model_options_router
from .routes.workspace_model_selection import router as workspace_model_selection_router

internal_v1_router = APIRouter(prefix="/internal/v1")
internal_v1_router.include_router(health_router)
internal_v1_router.include_router(billing_router)
internal_v1_router.include_router(invoke_router)
internal_v1_router.include_router(speech_router)
internal_v1_router.include_router(models_router)
internal_v1_router.include_router(workspace_default_router)
internal_v1_router.include_router(workspace_model_selection_router)
internal_v1_router.include_router(workspace_model_options_router)
internal_v1_router.include_router(model_supply_platform_router)
internal_v1_router.include_router(pricing_router)
internal_v1_router.include_router(platform_models_router)
internal_v1_router.include_router(platform_channels_router)
internal_v1_router.include_router(metrics_router)

__all__ = ["internal_v1_router"]
