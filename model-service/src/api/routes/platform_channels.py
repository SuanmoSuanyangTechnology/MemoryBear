"""平台内部渠道开通、授权及物理删除前清理。目标租户来自受信主体。"""

from __future__ import annotations

import secrets
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from redbear_model.bindings.client import internal_token
from redbear_model.platform_access import SYSTEM, AccessBatch
from sqlalchemy.orm import Session

from ...errors import BizCode, BusinessException
from ...services.platform_channel_service import PlatformChannelService
from ..dependencies import Principal, get_principal, get_sync_db
from ..schemas.common import success
from ..schemas.platform import OpeningCleanup, PlatformChannelChangeRequest, PlatformChannelProvisionRequest
from ..schemas.response_schema import ApiResponse


def platform_caller(principal: Annotated[Principal, Depends(get_principal)]) -> Principal:
    if principal.source != "platform_admin":
        raise BusinessException("仅平台内部调用", BizCode.FORBIDDEN)
    return principal


DbSession = Annotated[Session, Depends(get_sync_db)]
Caller = Annotated[Principal, Depends(platform_caller)]

router = APIRouter(
    prefix="/platform/channels",
    tags=["Platform Channels"],
)


@router.post("", response_model=ApiResponse)
def provision_platform_channel(
    body: PlatformChannelProvisionRequest,
    db: DbSession,
    principal: Caller,
) -> dict:
    """保留旧请求体兼容调用方，仅按受信租户创建或复用本地渠道。"""
    if body.opening_id is not None and principal.actor_id != SYSTEM:
        raise BusinessException("仅系统开户可指定开通记录", BizCode.FORBIDDEN)
    result = PlatformChannelService.provision(
        db, tenant_id=principal.tenant_id, opening_id=body.opening_id
    )
    return success(data=result, msg="租户渠道供给成功")


def _require_provisioner(request: Request, principal: Principal) -> None:
    tokens = request.headers.getlist("X-Internal-Token")
    expected = internal_token()
    if (principal.actor_id != SYSTEM or principal.workspace_id is not None or not expected
            or len(tokens) != 1 or not secrets.compare_digest(expected.encode(), tokens[0].encode())):
        raise BusinessException("需要内部开通服务身份", BizCode.FORBIDDEN)


@router.post("/reconcile", response_model=ApiResponse)
def reconcile_access(request: Request, body: AccessBatch, db: DbSession, principal: Caller) -> dict:
    """限运营服务系统批次，不能借用单租户身份跨租户开通。"""
    _require_provisioner(request, principal)
    if principal.tenant_id != SYSTEM or SYSTEM in body.tenants:
        raise BusinessException("平台补齐租户范围无效", BizCode.FORBIDDEN)
    return success(data=PlatformChannelService.reconcile(db, body.tenants))


@router.post("/abort-opening", response_model=ApiResponse)
def abort_opening(request: Request, body: OpeningCleanup, db: DbSession, principal: Caller) -> dict:
    _require_provisioner(request, principal)
    if principal.tenant_id == SYSTEM:
        raise BusinessException("不能清理系统租户", BizCode.FORBIDDEN)
    deleted = PlatformChannelService.abort_opening(db, principal.tenant_id, body.opening_id)
    return success(data={"tenant_id": str(principal.tenant_id), "deleted": deleted})


@router.patch("/{channel_id}", response_model=ApiResponse)
def change_platform_channel(
    channel_id: UUID,
    body: PlatformChannelChangeRequest,
    db: DbSession,
    principal: Caller,
) -> dict:
    """仅显式管理员操作允许变更，登录和订单补绑使用的系统身份无此权限。"""
    if principal.actor_id.int == 0:
        raise BusinessException("需要平台管理员身份", BizCode.FORBIDDEN)
    result = PlatformChannelService.change(
        db,
        tenant_id=principal.tenant_id,
        channel_id=channel_id,
        action=body.action,
        expected_updated_at=body.expected_updated_at,
    )
    return success(data=result, msg="租户渠道变更成功")


@router.delete("", response_model=ApiResponse)
def delete_platform_channels(db: DbSession, principal: Caller) -> dict:
    """清理租户全部渠道（租户物理删除前置）；返回删除行数。"""
    deleted = PlatformChannelService.delete_tenant_channels(db, tenant_id=principal.tenant_id)
    return success(data={"deleted": deleted}, msg="租户渠道清理成功")
