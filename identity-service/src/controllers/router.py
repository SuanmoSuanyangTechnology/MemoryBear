from fastapi import APIRouter

from src.controllers import api_keys, auth, setup, tenant_menus, users, workspaces

api_router = APIRouter()
api_router.include_router(auth.router)
api_router.include_router(users.router)
api_router.include_router(workspaces.router)
api_router.include_router(workspaces.public_router)
api_router.include_router(api_keys.router)
api_router.include_router(setup.router)

# 租户菜单下发恒注册：两版同源于库内目录与授权，无形态分支。
# 企业集群的网关可继续把 /api/menus 转发到 ops-service 的 /internal/v1/menus，
# 两者读同一套表，结果同义；网关路由不在本轮改动。
api_router.include_router(tenant_menus.router)
