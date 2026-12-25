"""Workspace model-selection validation (``/internal/v1/workspace-model-selection``).

The identity service posts the workspace slots and renders issues in its locale.
Live probes share the process client pool with model invocation.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.orm import Session

from ...runtime import ProcessRuntime
from ...schemas.workspace_model_selection_schema import (
    WorkspaceModelSelectionRequest,
)
from ...services.platform_probe import ProbeContext
from ...services.workspace_model_selection import validate_selection
from ..dependencies import Principal, get_principal, get_runtime, get_sync_db
from ..schemas.common import success
from ..schemas.response_schema import ApiResponse

DbSession = Annotated[Session, Depends(get_sync_db)]
Caller = Annotated[Principal, Depends(get_principal)]

router = APIRouter(
    prefix="/workspace-model-selection",
    tags=["Workspace Model Selection"],
)


@router.post("/validate", response_model=ApiResponse)
async def validate_workspace_model_selection(
    request: Request,
    body: WorkspaceModelSelectionRequest,
    db: DbSession,
    principal: Caller,
    runtime: Annotated[ProcessRuntime, Depends(get_runtime)],
) -> dict:
    """Run the workspace model-selection static gate or live probes."""

    result = await validate_selection(
        db,
        tenant_id=principal.tenant_id,
        selection=body.selection,
        context=ProbeContext.from_request(request, principal),
        client_pool=runtime.model_runtime.pool,
        static_check=body.static_check,
        probe_slots=body.probe_slots,
    )
    return success(data=result)
