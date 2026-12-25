"""Validate caller-supplied knowledge model IDs against the shared model registry."""

from __future__ import annotations

import uuid
from collections.abc import Mapping

from redbear_model import ModelConfigSnapshot, ModelProvider
from redbear_model.knowledge import KNOWLEDGE_MODEL_FIELDS, matches_knowledge_model_field
from sqlalchemy.ext.asyncio import AsyncSession

from ..api.dependencies import Principal
from ..errors.mapping import map_model_error
from ..errors.model_errors import MODEL_FIELD_ROLES, ModelFailure, model_error
from ..integrations.model.errors import (
    ModelInvokeClientError,
    ModelInvokeFailedError,
    ModelInvokeProtocolError,
)
from ..integrations.model.invoke import ModelCallContext
from ..integrations.model.runtime import ModelInvokeRuntime
from ..repositories.model_registry import AsyncSQLModelRegistry


def knowledge_model_accessible(config: ModelConfigSnapshot, tenant_id: uuid.UUID) -> bool:
    return config.is_active and not config.is_deprecated and (
        config.tenant_id == tenant_id
        or config.provider == ModelProvider.SPEEDBEAR and config.is_public
    )


async def validate_requested_knowledge_model_availability(
    values: Mapping[str, uuid.UUID | None],
    principal: Principal,
    model_runtime: ModelInvokeRuntime,
    *,
    optional_defaults: bool = False,
) -> set[uuid.UUID]:
    """显式选择不可用时报错，空间可选默认仅继承当前有渠道且未弃用的配置。"""
    checked: set[uuid.UUID] = set()
    context = ModelCallContext(
        tenant_id=principal.tenant_id,
        actor_id=principal.actor_id,
        actor_name=principal.actor_name,
        workspace_id=principal.workspace_id,
    )
    for field_name in KNOWLEDGE_MODEL_FIELDS:
        model_id = values.get(field_name)
        if model_id is None or model_id in checked:
            continue
        try:
            available = await model_runtime.invoke_client.is_model_available(model_id, context)
        except (ModelInvokeFailedError, ModelInvokeProtocolError) as exc:
            raise map_model_error(exc, model_role=MODEL_FIELD_ROLES[field_name]) from exc
        except ModelInvokeClientError as exc:
            raise model_error(
                MODEL_FIELD_ROLES[field_name],
                ModelFailure.TEMPORARILY_UNAVAILABLE,
                previous_status=503,
            ) from exc
        if available:
            checked.add(model_id)
        elif not optional_defaults:
            raise model_error(MODEL_FIELD_ROLES[field_name], ModelFailure.CONFIG_INVALID)
    return checked


async def validate_requested_knowledge_models(
    db: AsyncSession,
    values: Mapping[str, uuid.UUID | None],
    tenant_id: uuid.UUID,
) -> None:
    """Check non-null IDs from the original request, never inherited or stored bindings."""
    requested = {
        field_name: model_id
        for field_name in KNOWLEDGE_MODEL_FIELDS
        if (model_id := values.get(field_name)) is not None
    }
    if not requested:
        return

    registry = AsyncSQLModelRegistry(db)
    configs: dict[uuid.UUID, ModelConfigSnapshot] = {}
    for field_name, model_id in requested.items():
        if model_id not in configs:
            try:
                config = await registry.get_model_config(model_id, tenant_id)
            except Exception as exc:
                raise map_model_error(exc, model_role=MODEL_FIELD_ROLES[field_name]) from exc
            # Fold missing, invisible, deprecated and inactive configs into one public
            # error to avoid disclosing model state.
            if config is None or not knowledge_model_accessible(config, tenant_id):
                raise model_error(MODEL_FIELD_ROLES[field_name], ModelFailure.CONFIG_INVALID)
            configs[model_id] = config
        model = configs[model_id]
        if not matches_knowledge_model_field(field_name, model.profile, model.provider):
            raise model_error(MODEL_FIELD_ROLES[field_name], ModelFailure.CAPABILITY_MISMATCH)
