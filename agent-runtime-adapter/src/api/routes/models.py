"""Tenant-visible model list proxy."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter

from ...services.model_catalog import fetch_models
from ..dependencies import PrincipalDep, RuntimeDep
from ..schemas.common import success

router = APIRouter(prefix="/agent-runtime", tags=["Agent Runtime Models"])


@router.get("/models")
async def list_models(
    principal: PrincipalDep,
    runtime: RuntimeDep,
) -> dict[str, Any]:
    models = await fetch_models(runtime.models, principal)
    return success(models)


__all__ = ["router"]
