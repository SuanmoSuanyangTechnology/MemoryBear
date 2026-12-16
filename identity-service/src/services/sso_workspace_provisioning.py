"""SSO workspace provisioning (P2-W4).

The SSO module stopped creating workspaces, memory configs and workspace API
keys in-process when ops-service took over ``premium/sso``; identity is the
write owner of these tables (D7) and these internals mirror the host
``SSOService`` semantics one-for-one. The compensation delete keeps the host's
all-or-nothing visibility: a workspace that already gained members, invites or
API keys is never removed (decision D3).

Rejections reuse ``ProvisioningRejected``: the wire-frozen ``BizCode`` HTTP
mapping cannot express every outcome, so callers branch on ``reason``.

Known deviations from the host, recorded on purpose:

* the acting superuser is required for every storage type -- the identity
  model gate runs as that actor, while the host only required one on the rag
  branch;
* the workspace quota is not checked -- the host SSO path did not check it
  either.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from error_core.codes import BizCode
from pydantic import ValidationError
from sqlalchemy import delete, func, select
from sqlalchemy.orm import Session

from src.core.datetime_utils import to_timestamp_ms
from src.core.exceptions import BusinessException
from src.integrations import model_service
from src.models.api_key_model import ApiKey
from src.models.memory_config_model import MemoryConfig
from src.models.user_model import User
from src.models.workspace_model import WorkspaceInvite, WorkspaceMember
from src.repositories import end_user_repository, management
from src.schemas import api_key_schema
from src.schemas.workspace_schema import WorkspaceCreate
from src.services import api_key_service, workspace_service
from src.services.sso_provisioning import ProvisioningRejected

logger = logging.getLogger(__name__)

_LANGUAGE = "zh"
_EXPLICIT_MODEL_SLOTS = ("llm", "embedding", "rerank")

_WORKSPACE_REASON_BY_CODE = {
    BizCode.RESOURCE_ALREADY_EXISTS: "workspace_name_exists",
    BizCode.INVALID_PARAMETER: "model_unavailable",
    BizCode.CONFIG_MISSING: "default_model_config_not_found",
}

_API_KEY_REASON_BY_CODE = {
    BizCode.API_KEY_DUPLICATE_NAME: "api_key_name_exists",
    BizCode.APP_NOT_PUBLISHED: "app_not_published",
}


def _reject(reason: str, code: BizCode, message: str = "") -> ProvisioningRejected:
    return ProvisioningRejected(reason, code, message)


def _require_tenant(db: Session, tenant_id: uuid.UUID) -> None:
    if management.get_tenant_by_id(db, tenant_id) is None:
        raise _reject(
            "tenant_not_found", BizCode.NOT_FOUND, f"tenant {tenant_id} not found"
        )


def _first_superuser(
    db: Session, tenant_id: uuid.UUID, *, is_active: bool | None
) -> User | None:
    users = management.get_superusers_by_tenant(db, tenant_id, is_active=is_active)
    return users[0] if users else None


def _resolve_model_slots(
    tenant_id: uuid.UUID,
    actor_id: uuid.UUID,
    actor_name: str | None,
    llm_id: uuid.UUID | None,
    embedding_id: uuid.UUID | None,
    rerank_id: uuid.UUID | None,
) -> dict[str, str]:
    """Fill the three required slots; missing ones take the catalog's first item."""

    slots: dict[str, str] = {
        "llm": str(llm_id) if llm_id else "",
        "embedding": str(embedding_id) if embedding_id else "",
        "rerank": str(rerank_id) if rerank_id else "",
    }
    if all(slots.values()):
        return slots
    options = model_service.get_workspace_model_options(
        tenant_id=tenant_id,
        actor_id=actor_id,
        actor_name=actor_name,
        language=_LANGUAGE,
    )
    for slot in _EXPLICIT_MODEL_SLOTS:
        if slots[slot]:
            continue
        candidates = options.get(slot) or []
        if not candidates:
            raise _reject(
                "model_unavailable",
                BizCode.INVALID_PARAMETER,
                f"no {slot} model available for tenant {tenant_id}",
            )
        slots[slot] = str(candidates[0]["id"])
    return slots


def _map_workspace_exception(exc: BusinessException) -> ProvisioningRejected:
    code = exc.code if isinstance(exc.code, BizCode) else BizCode.BAD_REQUEST
    reason = _WORKSPACE_REASON_BY_CODE.get(code, "business")
    # ``business`` keeps the original code (possibly an unregistered integer)
    # so the caller can re-raise the same host-level failure.
    return _reject(reason, exc.code, exc.message)


def create_workspace_for_sso(
    db: Session,
    *,
    tenant_id: uuid.UUID,
    name: str,
    description: str | None,
    storage_type: str,
    llm_id: uuid.UUID | None,
    embedding_id: uuid.UUID | None,
    rerank_id: uuid.UUID | None,
    external_user_id: str | None = None,
) -> dict[str, Any]:
    """Create a workspace + default memory config as the tenant superuser.

    ``external_user_id`` is accepted for call symmetry with the host SSO
    signature; end-user binding only happens on API keys.
    """

    _require_tenant(db, tenant_id)
    actor = _first_superuser(db, tenant_id, is_active=True)
    if actor is None:
        raise _reject(
            "admin_not_found",
            BizCode.NOT_FOUND,
            f"tenant {tenant_id} has no active superuser",
        )
    # Snapshot the actor before ending the guard read transaction: rollback
    # expires the ORM user and a later access would re-open it around the HTTP
    # call below.
    actor_id = actor.id
    actor_name = actor.username

    try:
        if llm_id or embedding_id or rerank_id:
            # The guard reads autobegin a transaction; end it so no pooled
            # connection is held across the model-service call.
            db.rollback()
            slots = _resolve_model_slots(
                tenant_id, actor_id, actor_name, llm_id, embedding_id, rerank_id
            )
            workspace_in = WorkspaceCreate(
                name=name,
                description=description,
                storage_type=storage_type,
                llm=slots["llm"],
                embedding=slots["embedding"],
                rerank=slots["rerank"],
                is_default_config=False,
            )
        else:
            # No explicit slots: let identity resolve the singleton preset.
            workspace_in = WorkspaceCreate(
                name=name,
                description=description,
                storage_type=storage_type,
                is_default_config=True,
            )
        created = workspace_service.create_workspace(
            db, workspace=workspace_in, user=actor, language=_LANGUAGE
        )
    except BusinessException as exc:
        raise _map_workspace_exception(exc) from exc

    logger.info(
        "SSO workspace created: tenant_id=%s workspace_id=%s", tenant_id, created.id
    )
    return {
        "id": str(created.id),
        "name": created.name,
        "created_at": to_timestamp_ms(created.created_at),
        "memory_config_id": (
            str(created.memory_config) if created.memory_config else None
        ),
        "creator_id": str(actor.id),
        "llm": str(created.llm) if created.llm else None,
        "embedding": str(created.embedding) if created.embedding else None,
        "rerank": str(created.rerank) if created.rerank else None,
    }


def _member_count(db: Session, workspace_id: uuid.UUID) -> int:
    """Count membership rows in any state.

    Workspace creation inserts no membership rows, so every row means real
    usage; inactive rows still reference the workspace through the physical
    foreign key, so they must block the delete too.
    """

    return db.execute(
        select(func.count())
        .select_from(WorkspaceMember)
        .where(WorkspaceMember.workspace_id == workspace_id)
    ).scalar_one()


def _has_workspace_invites(db: Session, workspace_id: uuid.UUID) -> bool:
    return (
        db.execute(
            select(WorkspaceInvite.id)
            .where(WorkspaceInvite.workspace_id == workspace_id)
            .limit(1)
        ).first()
        is not None
    )


def _has_api_keys(db: Session, workspace_id: uuid.UUID) -> bool:
    return (
        db.execute(
            select(ApiKey.id).where(ApiKey.workspace_id == workspace_id).limit(1)
        ).first()
        is not None
    )


def _delete_memory_configs(db: Session, workspace_id: uuid.UUID) -> None:
    db.execute(delete(MemoryConfig).where(MemoryConfig.workspace_id == workspace_id))


def delete_created_workspace(
    db: Session, *, tenant_id: uuid.UUID, workspace_id: uuid.UUID
) -> dict[str, bool]:
    """Compensate a failed SSO provisioning; refuse when the workspace is used.

    Guard (decision D3): any membership row (active or not), any invite or any
    API key means the workspace is no longer a provisioning artifact -- keep it.
    """

    workspace = management.get_workspace_by_id(db, workspace_id)
    if workspace is None or workspace.tenant_id != tenant_id:
        raise _reject(
            "workspace_not_found",
            BizCode.WORKSPACE_NOT_FOUND,
            f"workspace {workspace_id} not found",
        )
    if (
        _member_count(db, workspace_id) > 0
        or _has_workspace_invites(db, workspace_id)
        or _has_api_keys(db, workspace_id)
    ):
        raise _reject(
            "workspace_not_empty",
            BizCode.BAD_REQUEST,
            f"workspace {workspace_id} is not empty",
        )
    try:
        _delete_memory_configs(db, workspace_id)
        db.delete(workspace)
        db.commit()
    except Exception:
        db.rollback()
        raise
    return {"deleted": True}


def _api_key_schema(
    payload: dict[str, Any], resource_id: Any
) -> api_key_schema.ApiKeyCreate:
    try:
        return api_key_schema.ApiKeyCreate(
            name=payload.get("name"),
            description=payload.get("description"),
            type=payload.get("type") or "service",
            scopes=payload.get("scopes") or [],
            user_id=payload.get("external_user_id"),
            resource_id=resource_id,
            rate_limit=payload.get("rate_limit", 50),
            daily_request_limit=payload.get("daily_request_limit", 100000),
            expires_at=payload.get("expires_at"),
        )
    except ValidationError as exc:
        # Host parity: the controller translated schema errors into a 400.
        message = exc.errors()[0].get("msg") if exc.errors() else "请求参数校验失败"
        raise _reject("business", BizCode.BAD_REQUEST, message) from exc


def create_workspace_api_key(
    db: Session, *, tenant_id: uuid.UUID, workspace_id: uuid.UUID, payload: dict[str, Any]
) -> dict[str, Any]:
    """Create a workspace API key as the tenant superuser (host semantics)."""

    _require_tenant(db, tenant_id)
    workspace = management.get_workspace_by_id(db, workspace_id)
    if workspace is None or workspace.tenant_id != tenant_id:
        raise _reject(
            "workspace_not_found",
            BizCode.WORKSPACE_NOT_FOUND,
            f"workspace {workspace_id} not found",
        )
    # Host lookup: superuser flag only, no active filter.
    admin = _first_superuser(db, tenant_id, is_active=None)
    if admin is None:
        raise _reject(
            "admin_not_found", BizCode.NOT_FOUND, f"tenant {tenant_id} has no superuser"
        )

    resource_id = payload.get("resource_id")
    if not resource_id and (payload.get("type") or "service") == "service":
        # The host defaults SERVICE keys to the workspace itself.
        resource_id = workspace.id

    data = _api_key_schema(payload, resource_id)
    try:
        api_key_obj = api_key_service.create_api_key(
            db, workspace_id=workspace.id, user_id=admin.id, data=data
        )
    except BusinessException as exc:
        code = exc.code if isinstance(exc.code, BizCode) else BizCode.BAD_REQUEST
        reason = _API_KEY_REASON_BY_CODE.get(code, "business")
        raise _reject(reason, exc.code, exc.message) from exc

    # Memory keys bind/resolve the end user so memories stay per end user.
    end_user_id = None
    other_id = None
    if "memory" in data.scopes and payload.get("external_user_id"):
        end_user_id, other_id = end_user_repository.get_or_create_end_user_mcp(
            db, workspace.id, payload["external_user_id"]
        )

    return {
        "id": str(api_key_obj.id),
        "name": api_key_obj.name,
        "api_key": api_key_obj.api_key,
        "type": api_key_obj.type,
        "scopes": api_key_obj.scopes or [],
        "resource_id": (
            str(api_key_obj.resource_id) if api_key_obj.resource_id else None
        ),
        "rate_limit": api_key_obj.rate_limit,
        "daily_request_limit": api_key_obj.daily_request_limit,
        "expires_at": to_timestamp_ms(api_key_obj.expires_at),
        "created_at": to_timestamp_ms(api_key_obj.created_at),
        "end_user_id": str(end_user_id) if end_user_id else None,
        "other_id": other_id,
    }


__all__ = [
    "create_workspace_api_key",
    "create_workspace_for_sso",
    "delete_created_workspace",
]
