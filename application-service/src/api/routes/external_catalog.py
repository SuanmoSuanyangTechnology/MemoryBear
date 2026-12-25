"""Tenant-facing external catalog routes (gateway rewrites /api → /internal/v1)."""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, Header, Query, Request
from mem_permission.enforcement import require_tenant_action, require_tenant_menu
from sqlalchemy.orm import Session

from ...api.dependencies import Principal, get_principal, get_runtime, get_sync_db
from ...api.schemas.common import success
from ...external_catalog.types import ResourceType
from ...permission_runtime import PermissionDb, get_permission_user
from ...runtime import ProcessRuntime
from ...schemas.external_catalog_schema import InstallRequest, PublicationRequest
from ...services.external_catalog_service import ExternalCatalogService

router = APIRouter(prefix="/external-catalog", tags=["external-catalog"])
DbSession = Annotated[Session, Depends(get_sync_db)]
Caller = Annotated[Principal, Depends(get_principal)]
RuntimeDep = Annotated[ProcessRuntime, Depends(get_runtime)]


def _service(db: Session, runtime: ProcessRuntime) -> ExternalCatalogService:
    return ExternalCatalogService(
        db=db,
        gateway=runtime.market_gateway,
        settings=runtime.settings,
        idempotency=_idempotency(runtime),
    )


def _idempotency(runtime: ProcessRuntime):
    from ...external_catalog.idempotency import IdempotencyStore

    return IdempotencyStore(runtime.redis.sync_client())


@router.post("/publications", summary="投稿到社区市场")
def create_publication(
    payload: PublicationRequest,
    db: DbSession,
    runtime: RuntimeDep,
    caller: Caller,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    service = _service(db, runtime)
    data = service.publish(
        caller.tenant_id, caller.actor_id, payload, idempotency_key
    )
    return success(data=data.model_dump(mode="json"))


@router.post(
    "/publications/{publication_id}/withdraw", summary="撤回投稿"
)
def withdraw_publication(
    publication_id: str,
    db: DbSession,
    runtime: RuntimeDep,
    caller: Caller,
):
    service = _service(db, runtime)
    data = service.withdraw(caller.tenant_id, caller.actor_id, publication_id)
    return success(data=data.model_dump(mode="json"))


@router.get(
    "/publications",
    summary="查询本地资源投稿状态",
    dependencies=[Depends(require_tenant_menu("business.application"))],
)
def get_publication_status(
    db: DbSession,
    runtime: RuntimeDep,
    caller: Caller,
    resource_type: Annotated[str, Query(...)],
    resource_id: Annotated[str, Query(...)],
):
    service = _service(db, runtime)
    data = service.publication_status(
        caller.tenant_id, resource_type, resource_id
    )
    return success(data=data.model_dump(mode="json"))


_INSTALL_CHECKS = {
    ResourceType.APP: require_tenant_action('business.market', 'acquire_app'),
    ResourceType.SKILL_PACKAGE: require_tenant_action('business.market', 'acquire_skill'),
    ResourceType.TOOL: require_tenant_action('business.market', 'acquire_tool'),
}


async def _authorized_install(
    payload: InstallRequest,
    request: Request,
    db: PermissionDb,
    user=Depends(get_permission_user),
) -> InstallRequest:
    # Authorize before idempotency replay. The service also validates the downloaded
    # bundle against this exact type before dispatching to the install adapter.
    await _INSTALL_CHECKS[payload.resource_type](request, user, db)
    await db.rollback()
    return payload


# Expose all three branches to startup reconciliation, not as runtime OR grants.
_app_spec, *_other_specs = [check.__permission_spec__ for check in _INSTALL_CHECKS.values()]
_authorized_install.__permission_spec__ = {
    **_app_spec,
    'alternatives': tuple((s['menu_code'], s['tab_code'], s['action_code']) for s in _other_specs),
}


@router.post("/installations", summary="从社区市场安装")
def create_installation(
    payload: Annotated[InstallRequest, Depends(_authorized_install)],
    db: DbSession,
    runtime: RuntimeDep,
    caller: Caller,
    idempotency_key: Annotated[str | None, Header(alias="Idempotency-Key")] = None,
):
    service = _service(db, runtime)
    data = service.install(
        caller.tenant_id, caller.actor_id, payload, idempotency_key
    )
    return success(data=data.model_dump(mode="json"))


@router.delete(
    "/installations/{resource_type}/{local_resource_id}", summary="卸载市场安装"
)
def delete_installation(
    resource_type: str,
    local_resource_id: str,
    db: DbSession,
    runtime: RuntimeDep,
    caller: Caller,
):
    service = _service(db, runtime)
    data = service.uninstall(
        caller.tenant_id, caller.actor_id, resource_type, local_resource_id
    )
    return success(data=data.model_dump(mode="json"))
