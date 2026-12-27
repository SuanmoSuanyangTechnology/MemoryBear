"""Internal model supply and pricing endpoints used by ops and runtime callers."""

from __future__ import annotations

import uuid
from typing import Annotated, Any

from fastapi import APIRouter, BackgroundTasks, Depends, Query
from sqlalchemy.orm import Session

from ...api.schemas.model_supply import (
    BatchListingUpdateRequest,
    CatalogFeaturesUpdateRequest,
    CatalogMetadataUpdateRequest,
    DefaultModelConfigUpdateRequest,
    ListingUpdateRequest,
    PriceUpdateRequest,
    WorkspaceDefaultResolveRequest,
)
from ...services import model_default_service
from ...services.model_catalog_service import (
    ModelCatalogService,
    ModelCatalogSyncService,
    run_catalog_sync_job,
    serialize_sync_job,
)
from ...services.model_pricing_service import ModelPricingService, serialize_price_version
from ..dependencies import Principal, get_principal, get_runtime, get_sync_db
from ..schemas.common import success
from ..schemas.response_schema import ApiResponse

platform_router = APIRouter(prefix="/platform", tags=["Platform Model Supply"])
workspace_default_router = APIRouter(
    prefix="/workspace-model-defaults", tags=["Workspace Model Defaults"]
)
pricing_router = APIRouter(prefix="/pricing", tags=["Pricing"])

DbSession = Annotated[Session, Depends(get_sync_db)]
Caller = Annotated[Principal, Depends(get_principal)]
Runtime = Annotated[Any, Depends(get_runtime)]


@platform_router.post("/catalog/sync", response_model=ApiResponse)
def start_catalog_sync(
    background_tasks: BackgroundTasks,
    db: DbSession,
    principal: Caller,
    runtime: Runtime,
):
    job = ModelCatalogSyncService.start(db, requested_by=principal.actor_id)
    background_tasks.add_task(run_catalog_sync_job, runtime, job.id)
    return success(data={"job_id": str(job.id), "status": job.status}, msg="模型目录同步已受理")


@platform_router.get("/catalog/sync-jobs/{job_id}", response_model=ApiResponse)
def get_catalog_sync_job(
    job_id: uuid.UUID,
    db: DbSession,
):
    job = ModelCatalogSyncService.get_job(db, job_id)
    return success(data=serialize_sync_job(job))


@platform_router.get("/catalog/sync-report/{job_id}", response_model=ApiResponse)
def get_catalog_sync_report(
    job_id: uuid.UUID,
    db: DbSession,
    page: int = Query(1, ge=1),
    pagesize: int = Query(20, ge=1, le=100),
):
    return success(
        data=ModelCatalogSyncService.get_report(db, job_id=job_id, page=page, pagesize=pagesize)
    )


@platform_router.get("/models", response_model=ApiResponse)
def list_catalog_models(
    db: DbSession,
    page: int = Query(1, ge=1),
    pagesize: int = Query(20, ge=1, le=100),
    keyword: str | None = Query(None, max_length=255, description="按模型展示名称模糊搜索"),
    listing_status: str | None = Query(None),
):
    return success(
        data=ModelCatalogService.list_models(
            db,
            page=page,
            pagesize=pagesize,
            keyword=keyword,
            listing_status=listing_status,
        )
    )


@platform_router.get("/models/{model_id}", response_model=ApiResponse)
def get_catalog_model(model_id: uuid.UUID, db: DbSession):
    return success(data=ModelCatalogService.get_model_detail(db, model_id))


@platform_router.post("/catalog/official-models/provision-tenant", response_model=ApiResponse)
def provision_official_models_for_tenant(
    db: DbSession,
    principal: Caller,
):
    from ...services.model_plaza_service import ModelPlazaService

    created = ModelPlazaService.provision_official_models_for_tenant(
        db, tenant_id=principal.tenant_id
    )
    return success(data={"created": created}, msg="官方模型补齐完成")


@platform_router.put("/models/{model_id}/metadata", response_model=ApiResponse)
def update_catalog_model_metadata(
    model_id: uuid.UUID,
    body: CatalogMetadataUpdateRequest,
    db: DbSession,
):
    return success(
        data=ModelCatalogService.update_metadata(
            db,
            model_id=model_id,
            published_at_ms=body.published_at,
            expected_updated_at_ms=body.updated_at,
        ),
        msg="模型资料更新成功",
    )


@platform_router.put("/models/{model_id}/features", response_model=ApiResponse)
def update_catalog_model_features(
    model_id: uuid.UUID,
    body: CatalogFeaturesUpdateRequest,
    db: DbSession,
    principal: Caller,
):
    return success(
        data=ModelCatalogService.update_features(
            db,
            model_id=model_id,
            features=body.features,
            expected_updated_at_ms=body.updated_at,
        ),
        msg="模型能力特征更新成功",
    )


@platform_router.put("/models/{model_id}/price", response_model=ApiResponse)
def configure_catalog_model_price(
    model_id: uuid.UUID,
    body: PriceUpdateRequest,
    db: DbSession,
    principal: Caller,
):
    row = ModelPricingService.create_price(
        db,
        model_id=model_id,
        pricing_mode=body.pricing_mode,
        markup_rate=body.markup_rate if body.markup_rate is not None else "",
        sale_prices=body.sale_prices,
        effective_at_ms=body.effective_at,
        actor_id=principal.actor_id,
        remark=body.remark,
    )
    return success(data=serialize_price_version(row), msg="模型售价配置成功")


@platform_router.get("/models/{model_id}/prices", response_model=ApiResponse)
def list_catalog_model_prices(
    model_id: uuid.UUID,
    db: DbSession,
    page: int = Query(1, ge=1),
    pagesize: int = Query(20, ge=1, le=100),
):
    return success(
        data=ModelPricingService.list_history(db, model_id=model_id, page=page, pagesize=pagesize)
    )


@platform_router.put("/models/{model_id}/listing", response_model=ApiResponse)
def set_catalog_model_listing(
    model_id: uuid.UUID,
    body: ListingUpdateRequest,
    db: DbSession,
    principal: Caller,
):
    return success(
        data=ModelCatalogService.set_listing(
            db,
            model_id=model_id,
            listing_status=body.listing_status,
            actor_id=principal.actor_id,
        ),
        msg="模型上架状态更新成功",
    )


@platform_router.post("/models/batch-listing", response_model=ApiResponse)
def batch_set_catalog_model_listing(
    body: BatchListingUpdateRequest,
    db: DbSession,
    principal: Caller,
):
    data = ModelCatalogService.batch_set_listing(
        db,
        model_base_ids=body.model_base_ids,
        listing_status=body.listing_status,
        actor_id=principal.actor_id,
    )
    msg = "模型批量上架完成" if body.listing_status == "listed" else "模型批量下架完成"
    return success(data=data, msg=msg)


@platform_router.get("/default-model-config", response_model=ApiResponse)
def get_platform_default_model_config(db: DbSession):
    return success(data=model_default_service.get_default_config(db))


@platform_router.put("/default-model-config", response_model=ApiResponse)
def update_platform_default_model_config(
    body: DefaultModelConfigUpdateRequest,
    db: DbSession,
):
    data = model_default_service.update_default_config(db, values=body.model_dump())
    return success(data=data, msg="默认模型配置更新成功")


@workspace_default_router.post("/resolve", response_model=ApiResponse)
def resolve_workspace_default_models(
    db: DbSession,
    principal: Caller,
    body: WorkspaceDefaultResolveRequest | None = None,
):
    selection = body.selection if body is not None else {}
    data = model_default_service.resolve_default_models_for_tenant(
        db, tenant_id=principal.tenant_id, selection=selection
    )
    return success(data=data, msg="默认模型解析成功")


@pricing_router.get("/effective", response_model=ApiResponse)
def get_effective_price(
    model_base_id: uuid.UUID,
    db: DbSession,
    billing_type: str = Query(..., min_length=1, max_length=32),
    at: int = Query(..., description="Logical request start timestamp in Unix milliseconds"),
):
    return success(
        data=ModelPricingService.effective_price(
            db, model_id=model_base_id, billing_type=billing_type, at_ms=at
        )
    )


__all__ = ["platform_router", "pricing_router", "workspace_default_router"]
