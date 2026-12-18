"""租户菜单下发（GET /api/menus，两版恒注册）。

数据源于库内目录与授权：本服务启动时按包内 base.json 幂等播种（企业部署
由 premium/ops 播种完整目录），运行时用包内 DatabaseGrantsProvider 读六表，
与路由判定同一份授权。菜单返回组装由 permission-core 提供，两版共用。
"""

from __future__ import annotations

from collections.abc import Callable

from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session

from mem_permission.constants import ROLE_SCOPE_TENANT
from mem_permission.enforcement import exempt, resolve_tenant_role
from mem_permission.menu_payload import assemble_sidebar_payload
from mem_permission.providers import Grants, get_provider

from src.core.deps import get_current_user
from src.core.response_utils import success
from src.db import get_db
from src.i18n import get_translator
from src.models.user_model import User
from src.schemas.response_schema import ApiResponse

router = APIRouter(prefix="/menus", tags=["Tenant - Menus"])

_EMPTY = Grants()


def build_tenant_menus(db: Session, user: User) -> dict:
    """按当前账号算出侧边栏与扁平权限集合（与路由判定同源读库）。"""

    workspace_id = getattr(user, "current_workspace_id", None)
    role_key = resolve_tenant_role(db, user) if workspace_id or getattr(user, "is_superuser", False) else None
    grants = get_provider().load(db, ROLE_SCOPE_TENANT, role_key) if role_key else _EMPTY

    return assemble_sidebar_payload(db, role_key, grants, include_inside=workspace_id is not None)


@router.get("", response_model=ApiResponse)
@exempt("本人菜单下发：按当前账号自身角色计算，是权限的消费方；套菜单鉴权会形成自锁")
def get_tenant_menus(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user),
    t: Callable = Depends(get_translator),
):
    """下发当前账号的侧边栏与扁平权限集合（与路由判定同源读库）。"""

    return success(data=build_tenant_menus(db, current_user), msg=t("common.success"))


__all__ = ["build_tenant_menus", "get_tenant_menus", "router"]
