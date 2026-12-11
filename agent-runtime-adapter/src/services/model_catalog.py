"""Model catalog proxy and creation-time visibility gate."""

from __future__ import annotations

import json
from typing import TYPE_CHECKING, Any

from ..errors import BizCode, BusinessException
from .facade_service import FacadeError, ModelServiceClient, invoke_headers

if TYPE_CHECKING:
    from .session_service import Principal


async def fetch_models(
    client: ModelServiceClient, principal: Principal
) -> list[dict[str, Any]]:
    headers = _model_headers(principal)
    try:
        response = await client.get_models(headers)
    except FacadeError as exc:
        raise BusinessException(exc.message, BizCode.SERVICE_UNAVAILABLE, cause=exc) from exc
    if response.status_code >= 400:
        raise BusinessException(
            f"model service error {response.status_code}",
            BizCode.SERVICE_UNAVAILABLE,
        )
    try:
        payload = response.json()
    except json.JSONDecodeError as exc:
        raise BusinessException(
            "model service returned malformed JSON", BizCode.SERVICE_UNAVAILABLE, cause=exc
        ) from exc
    if not isinstance(payload, dict) or payload.get("code") != 0:
        message = payload.get("msg") if isinstance(payload, dict) else None
        raise BusinessException(
            str(message or "model service rejected the request"),
            BizCode.SERVICE_UNAVAILABLE,
        )
    data = payload.get("data")
    if not isinstance(data, list):
        raise BusinessException(
            "model service returned no model list", BizCode.SERVICE_UNAVAILABLE
        )
    return [item for item in data if isinstance(item, dict)]


async def ensure_model_visible(
    client: ModelServiceClient, principal: Principal, model_config_id: str
) -> None:
    models = await fetch_models(client, principal)
    visible_ids = {str(model.get("id")) for model in models}
    if model_config_id not in visible_ids:
        raise BusinessException(
            f"model_config_id {model_config_id} is not visible to the caller",
            BizCode.INVALID_PARAMETER,
        )


def _model_headers(principal: Principal) -> dict[str, str]:
    from .model_token import ModelTokenClaims

    claims = ModelTokenClaims(
        tenant_id=principal.tenant_id,
        user_id=principal.user_id,
        workspace_id=principal.workspace_id,
        runtime_session_id="",
        model_config_id="",
        exp=0,
    )
    return invoke_headers(claims)
