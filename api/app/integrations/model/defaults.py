"""Default workspace model resolution through model-service."""
from __future__ import annotations

from typing import Any
from uuid import UUID

from app.core.error_codes import BizCode
from app.core.exceptions import BusinessException
from app.core.trace import get_trace_id
from app.integrations.model.contracts import MODEL_SOURCE_INTERNAL_API, ModelCallContext
from app.integrations.model.runtime import get_model_service_client

DEFAULT_WORKSPACE_MODELS_PATH = "/internal/v1/workspace-model-defaults/resolve"


def _business_code(value: Any) -> BizCode:
    try:
        return BizCode(int(value))
    except (TypeError, ValueError):
        return BizCode.BAD_REQUEST


async def resolve_default_workspace_models(
    *,
    tenant_id: UUID,
    actor_id: UUID | None,
    actor_name: str | None,
    selection: dict[str, str | None] | None = None,
) -> dict[str, str]:
    context = ModelCallContext(
        actor_id=actor_id,
        actor_name=actor_name,
        tenant_id=tenant_id,
        workspace_id=None,
        trace_id=get_trace_id(),
        source=MODEL_SOURCE_INTERNAL_API,
    )
    payload = {
        "selection": {
            slot: value for slot, value in (selection or {}).items() if value is not None
        }
    }
    result = await get_model_service_client().call(
        "POST", DEFAULT_WORKSPACE_MODELS_PATH, context=context, payload=payload
    )
    envelope = result.payload
    if result.status_code < 300 and isinstance(envelope, dict) and envelope.get("code") == 0:
        data = envelope.get("data")
        if isinstance(data, dict):
            return {str(key): str(value) for key, value in data.items()}
    if isinstance(envelope, dict) and envelope.get("msg"):
        raise BusinessException(
            str(envelope["msg"]), code=_business_code(envelope.get("code"))
        )
    raise BusinessException("模型服务暂不可用", code=BizCode.SERVICE_UNAVAILABLE)
