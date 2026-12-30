"""Tool family management routes.

Mirrors the monolith ``tool_controller`` endpoints: list, detail, CRUD, active
toggle, method discovery, statistics, schema parsing, enums and the
execution-plane trio (execute, connection test, MCP tool sync). Async service
methods that bridge to MCP discovery or tool execution hop back to the server
loop with ``anyio.from_thread.run`` — a fresh ``asyncio.run`` loop breaks the
process-wide async DB pool, Redis and HTTP clients bound to that loop.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Annotated

import anyio.from_thread
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from sqlalchemy.orm import Session

from mem_permission.enforcement import exempt, require_either_tenant_tab, require_tenant_action, require_tenant_read, require_tenant_tab

from ...errors import BizCode, BusinessException
from ...models.tool_model import AuthType, ToolStatus, ToolType
from ...permission_runtime import PermissionDb, get_permission_user, workspace_member_guard
from ...runtime import ProcessRuntime
from ...schemas.tool_schema import (
    CustomToolTestRequest,
    ParseSchemaRequest,
    ToolActiveUpdate,
    ToolCreateRequest,
    ToolExecuteRequest,
    ToolMethodsBatchRequest,
    ToolUpdateRequest,
)
from ...services.tool_service import ToolService
from ..dependencies import API_KEY_ID_HEADER, Principal, get_principal, get_runtime, get_sync_db
from ..schemas.common import success
from ..schemas.response_schema import ApiResponse

router = APIRouter(prefix="/tools", tags=["Tool System"])

DbSession = Annotated[Session, Depends(get_sync_db)]
Caller = Annotated[Principal, Depends(get_principal)]
RuntimeDep = Annotated[ProcessRuntime, Depends(get_runtime)]

_TOOL_TAB = ("business.resources", "tool")
_resource_tool_read = require_tenant_tab(*_TOOL_TAB, resource_guard="resource_center_read")
_tool_tab_read = require_either_tenant_tab(
    _TOOL_TAB, ("business.application", "orchestration"), resource_guard="none"
)


async def _tool_read(
    request: Request,
    db: PermissionDb,
    user: Annotated[object, Depends(get_permission_user)],
    matched: Annotated[tuple[str, str], Depends(_tool_tab_read)],
):
    # 只有资源中心页签允许在空间外读取；编排和 Key 调用保留空间校验。
    if matched != _TOOL_TAB or getattr(request.state, "is_api_key", False):
        try:
            if not await workspace_member_guard(request, user, db):
                raise HTTPException(status_code=403, detail="无权访问该资源")
        finally:
            await db.rollback()
    return matched


@router.get(
    "/statistics",
    summary="获取工具统计信息",
    response_model=ApiResponse,
    dependencies=[Depends(_resource_tool_read)],
)
def get_tool_statistics(db: DbSession, principal: Caller):
    """Get tool statistics"""
    try:
        stats = ToolService(db).get_tool_statistics(principal.tenant_id)
        return success(data=stats, msg="获取统计信息成功")
    except Exception as e:
        raise BusinessException(str(e), BizCode.INTERNAL_ERROR) from e


@router.get(
    "",
    summary="获取工具列表",
    response_model=ApiResponse,
    dependencies=[Depends(_tool_read)],
)
def list_tools(
        db: DbSession,
        principal: Caller,
        runtime: RuntimeDep,
        name: str | None = Query(None),
        tool_type: str | None = Query(None),
        status: str | None = Query(None),
        include_external_status: bool = Query(False),
):
    """List tools"""
    # An unknown enum value is a caller error, not a server fault. Building the
    # enum lazily inside the ``try`` below turned it into ``INTERNAL_ERROR``
    # (500), which tells an integration that the tool registry is broken.
    invalid = [
        {"loc": ("query", field), "msg": f"非法取值: {value}", "type": "enum"}
        for field, value, enum in (
            ("tool_type", tool_type, ToolType),
            ("status", status, ToolStatus),
        )
        if value and value not in {member.value for member in enum}
    ]
    if invalid:
        raise RequestValidationError(invalid)

    try:
        service = ToolService(db)
        # Make sure the builtin tools are initialized
        service.ensure_builtin_tools_initialized(principal.tenant_id)

        # Fetch the tool list
        tools = service.list_tools(
            tenant_id=principal.tenant_id,
            name=name,
            tool_type=ToolType(tool_type) if tool_type else None,
            status=ToolStatus(status) if status else None
        )
        tools = asyncio.run(service.enrich_tool_provenance(
            tools,
            principal.tenant_id,
            runtime.market_gateway,
            include_external_status,
        ))
        return success(data=tools, msg="获取工具列表成功")
    except Exception as e:
        raise BusinessException(str(e), BizCode.INTERNAL_ERROR) from e


@router.post(
    "/methods/batch",
    summary="批量获取工具方法",
    response_model=ApiResponse,
    dependencies=[Depends(_tool_read)],
)
def get_tool_methods_batch(request: ToolMethodsBatchRequest, db: DbSession, principal: Caller):
    """Batch method lookup for the app tool selector."""
    try:
        items, missing = asyncio.run(
            ToolService(db).get_tool_methods_batch(
                request.tool_ids, principal.tenant_id
            )
        )
        return success(
            data={"items": items, "missing_tool_ids": missing},
            msg="获取工具方法成功",
        )
    except Exception as e:
        raise BusinessException(str(e), BizCode.INTERNAL_ERROR) from e


@router.get(
    "/{tool_id}/methods",
    summary="获取工具的所有方法",
    response_model=ApiResponse,
    dependencies=[Depends(_tool_read)],
)
def get_tool_methods(tool_id: str, db: DbSession, principal: Caller):
    """Get all methods of a tool"""
    # A malformed path id is a caller error and answers like an absent tool. Only
    # the parse is guarded: anything failing later (service construction, MCP
    # discovery) is a genuine fault and must stay a 500 instead of being
    # mislabelled "not found".
    try:
        uuid.UUID(tool_id)
    except (ValueError, TypeError):
        raise BusinessException("工具不存在", BizCode.TOOL_NOT_FOUND)
    try:
        methods = asyncio.run(ToolService(db).get_tool_methods(tool_id, principal.tenant_id))
        if methods is None:
            raise BusinessException("工具不存在", BizCode.TOOL_NOT_FOUND)
        return success(data=methods, msg="获取工具方法成功")
    except BusinessException:
        raise
    except Exception as e:
        raise BusinessException(str(e), BizCode.INTERNAL_ERROR) from e


@router.get(
    "/{tool_id}",
    summary="获取工具详情",
    response_model=ApiResponse,
)
def get_tool(
        tool_id: str,
        matched: Annotated[tuple, Depends(require_tenant_read(
            (*_TOOL_TAB, None), ("business.application", None, None),
            resource_guard="resource_center_read",
        ))],
        db: DbSession,
        principal: Caller,
        runtime: RuntimeDep,
        include_external_status: bool = Query(False),
):
    """Get tool details"""
    service = ToolService(db)
    try:
        tool = service.get_tool_detail(tool_id, principal.tenant_id)
    except (ValueError, TypeError):
        tool = None
    if not tool:
        raise BusinessException("工具不存在", BizCode.TOOL_NOT_FOUND)
    if matched[:2] != _TOOL_TAB:
        return success(data={"tool_type": tool.tool_type}, msg="获取工具详情成功")
    tool = asyncio.run(service.enrich_tool_detail(
        tool,
        principal.tenant_id,
        runtime.market_gateway,
        include_external_status,
    ))
    return success(data=tool, msg="获取工具详情成功")


@router.post(
    "",
    summary="创建工具",
    response_model=ApiResponse,
    dependencies=[
        Depends(
            require_tenant_action(
                "business.resources", "create", "tool", resource_guard="workspace_member"
            )
        )
    ],
)
def create_tool(
    request: ToolCreateRequest,
    http_request: Request,
    db: DbSession,
    principal: Caller,
):
    """Create a tool.

    On the ``/v1`` face (gateway-injected ``X-Api-Key-ID``) only ``mcp`` is
    accepted. A ``custom`` tool carries a caller-supplied ``server_url`` that the
    service fetches at creation time, and ``/v1/skills/packages/import`` already
    had to be allow-listed for the same reason — the API-key face must not turn
    an integration credential into an arbitrary outbound request. ``builtin`` is
    rejected by the service for everyone, and ``workflow`` tools only come out of
    a workflow publish, so neither needs a v1 branch here.

    The JWT face is untouched: the console still creates custom tools.
    """
    # Outside the try: that block rewrites every ``BusinessException`` into the
    # legacy ``BAD_REQUEST`` shape and drops ``data``, which would erase the
    # ``reason`` below. This one rejection must keep its own code and payload.
    if http_request.headers.get(API_KEY_ID_HEADER) and request.tool_type != ToolType.MCP:
        raise BusinessException(
            "API Key 只允许创建 MCP 类型工具",
            BizCode.INVALID_PARAMETER,
            data={"reason": "TOOL_TYPE_NOT_OPEN", "tool_type": request.tool_type.value},
        )

    try:
        # Merge the MCP source fields into config
        if request.tool_type == ToolType.MCP:
            for key in ("source_channel", "market_id", "market_config_id", "mcp_service_id"):
                val = getattr(request, key, None)
                if val is not None:
                    request.config[key] = val
        tool_id = asyncio.run(ToolService(db).create_tool(
            name=request.name,
            tool_type=request.tool_type,
            tenant_id=principal.tenant_id,
            icon=request.icon,
            description=request.description,
            config=request.config,
            tags=request.tags
        ))
        return success(data={"tool_id": tool_id}, msg="工具创建成功")
    except BusinessException as e:
        # Legacy wire shape: every create rejection answered 400 (a duplicate
        # name would map to 409 through its own code).
        raise BusinessException(e.message, BizCode.BAD_REQUEST) from e
    except ValueError as e:
        raise BusinessException(str(e), BizCode.BAD_REQUEST) from e
    except HTTPException:
        raise
    except Exception as e:
        raise BusinessException(str(e), BizCode.INTERNAL_ERROR) from e


@router.put(
    "/{tool_id}",
    summary="更新工具",
    response_model=ApiResponse,
    dependencies=[
        Depends(
            require_tenant_action(
                "business.resources", "update", "tool", resource_guard="workspace_member"
            )
        )
    ],
)
def update_tool(tool_id: str, request: ToolUpdateRequest, db: DbSession, principal: Caller):
    """Update a tool"""
    is_enabled = request.is_enabled
    if is_enabled is None:
        is_enabled = (request.config or {}).get("is_enabled")
    try:
        success_flag = ToolService(db).update_tool(
            tool_id=tool_id,
            tenant_id=principal.tenant_id,
            name=request.name,
            description=request.description,
            icon=request.icon,
            config=request.config,
            is_enabled=is_enabled,
            tags=request.tags
        )
        if not success_flag:
            raise BusinessException("工具不存在", BizCode.TOOL_NOT_FOUND)
        return success(msg="工具更新成功")
    except BusinessException:
        raise
    except ValueError as e:
        raise BusinessException(str(e), BizCode.BAD_REQUEST) from e
    except HTTPException:
        raise
    except Exception as e:
        raise BusinessException(str(e), BizCode.INTERNAL_ERROR) from e


@router.delete(
    "/{tool_id}",
    summary="删除工具",
    response_model=ApiResponse,
    dependencies=[
        Depends(
            require_tenant_action(
                "business.resources", "delete", "tool", resource_guard="workspace_member"
            )
        )
    ],
)
def delete_tool(tool_id: str, db: DbSession, principal: Caller):
    """Delete a tool (soft delete, is_active=False)"""
    try:
        success_flag = ToolService(db).delete_tool(tool_id, principal.tenant_id)
        if not success_flag:
            raise BusinessException("工具不存在", BizCode.TOOL_NOT_FOUND)
        return success(msg="工具删除成功")
    except ValueError as e:
        raise BusinessException(str(e), BizCode.BAD_REQUEST) from e
    except BusinessException:
        raise
    except Exception as e:
        raise BusinessException(str(e), BizCode.INTERNAL_ERROR) from e


@router.patch(
    "/{tool_id}/active",
    summary="设置工具可用状态",
    response_model=ApiResponse,
    dependencies=[
        Depends(
            require_tenant_action(
                "business.resources", "update", "tool", resource_guard="workspace_member"
            )
        )
    ],
)
def set_tool_active(tool_id: str, request: ToolActiveUpdate, db: DbSession, principal: Caller):
    """Set the tool availability state (enable / disable)

    - is_active=true: enable the tool
    - is_active=false: disable the tool (equivalent to deleting, but recoverable)
    """
    try:
        success_flag = ToolService(db).set_tool_active(
            tool_id, principal.tenant_id, request.is_active
        )
        if not success_flag:
            raise BusinessException("工具不存在", BizCode.TOOL_NOT_FOUND)
        action = "启用" if request.is_active else "禁用"
        return success(msg=f"工具已{action}")
    except ValueError as e:
        raise BusinessException(str(e), BizCode.BAD_REQUEST) from e
    except BusinessException:
        raise
    except Exception as e:
        raise BusinessException(str(e), BizCode.INTERNAL_ERROR) from e


@router.post(
    "/parse_schema",
    summary="解析OpenAPI schema",
    response_model=ApiResponse,
    dependencies=[
        Depends(
            require_tenant_read(
                ("business.resources", "tool", "create"),
                ("business.resources", "tool", "update"),
                resource_guard="workspace_member",
            )
        )
    ],
)
def parse_openapi_schema(request: ParseSchemaRequest, db: DbSession, principal: Caller):
    """Parse an OpenAPI schema"""
    try:
        result = ToolService.parse_openapi_schema(request.schema_content, request.schema_url)
        if result["success"] is False:
            raise BusinessException(result["message"], BizCode.BAD_REQUEST)
        return success(data=result, msg="Schema解析完成")
    except BusinessException:
        raise
    except Exception as e:
        raise BusinessException(str(e), BizCode.INTERNAL_ERROR) from e


@router.post(
    "/execution/execute",
    summary="执行工具",
    response_model=ApiResponse,
    dependencies=[Depends(require_tenant_tab(*_TOOL_TAB, resource_guard="workspace_member"))],
)
def execute_tool(request: ToolExecuteRequest, db: DbSession, principal: Caller):
    """Execute a tool"""
    try:
        async def _run():
            service = ToolService(db)
            return await service.execute_tool(
                tool_id=request.tool_id,
                parameters=request.parameters,
                tenant_id=principal.tenant_id,
                user_id=principal.actor_id,
                workspace_id=principal.workspace_id,
                timeout=request.timeout
            )

        # Hop back to the server's main loop instead of asyncio.run(): the process-wide async
        # DB pool, Redis client and HTTP clients are bound to that loop, and a fresh loop
        # per request made calls fail intermittently ("cannot determine tenant",
        # "Event loop is closed").
        result = anyio.from_thread.run(_run)
        if not result.success:
            code = (
                BizCode.BAD_REQUEST
                if result.error_code == "VALIDATION_ERROR"
                else BizCode.INTERNAL_ERROR
            )
            raise BusinessException(str(result.error), code)
        return success(
            data={
                "success": result.success,
                "data": result.data,
                "error": result.error,
                "execution_time": result.execution_time,
                "token_usage": result.token_usage
            },
            msg="工具执行完成"
        )
    except BusinessException:
        raise
    except HTTPException:
        raise
    except Exception as e:
        raise BusinessException(str(e), BizCode.INTERNAL_ERROR) from e


@router.post(
    "/{tool_id}/sync_mcp_tools",
    summary="同步MCP工具列表",
    response_model=ApiResponse,
    dependencies=[
        Depends(
            require_tenant_action(
                "business.resources", "update", "tool", resource_guard="workspace_member"
            )
        )
    ],
)
def sync_mcp_tools(tool_id: str, db: DbSession, principal: Caller):
    """Sync the MCP tool list"""
    try:
        # Same reason as ``execute_tool``: the MCP client's aiohttp session and the
        # process-wide async clients are bound to the server loop, so hop back to it
        # instead of opening a fresh loop with ``asyncio.run``.
        result = anyio.from_thread.run(
            ToolService(db).sync_mcp_tools, tool_id, principal.tenant_id
        )
        if not result.get("success", False):
            raise BusinessException(
                result.get("message", "工具列表同步失败"), BizCode.BAD_REQUEST
            )
        return success(data=result, msg="MCP工具列表同步完成")
    except BusinessException:
        raise
    except Exception as e:
        raise BusinessException(str(e), BizCode.INTERNAL_ERROR) from e


@router.post(
    "/{tool_id}/test",
    summary="测试工具连接",
    response_model=ApiResponse,
    dependencies=[Depends(require_tenant_tab(*_TOOL_TAB, resource_guard="workspace_member"))],
)
def test_tool_connection(
        tool_id: str,
        db: DbSession,
        principal: Caller,
        test_request: CustomToolTestRequest | None = None,
):
    """Test the tool connection"""
    try:
        if test_request:
            # Custom tool API test
            result = anyio.from_thread.run(
                ToolService(db).test_custom_tool,
                tool_id, principal.tenant_id,
                test_request.method, test_request.path, test_request.parameters,
            )
        else:
            # Plain connection test
            result = anyio.from_thread.run(
                ToolService(db).test_connection, tool_id, principal.tenant_id
            )
        if result["success"] is False:
            raise BusinessException(result["message"], BizCode.SERVICE_UNAVAILABLE)
        return success(data=result, msg="连接测试完成")
    except BusinessException:
        raise
    except Exception as e:
        raise BusinessException(str(e), BizCode.INTERNAL_ERROR) from e


@router.get("/enums/tool_types", summary="获取工具类型枚举", response_model=ApiResponse)
@exempt("枚举字典：不读业务数据，创建表单与筛选器都要用，不属菜单权限")
def get_tool_types():
    """Get the tool-type enum"""
    return success(
        data=[
            {"value": ToolType.BUILTIN.value, "label": "内置工具"},
            {"value": ToolType.CUSTOM.value, "label": "自定义工具"},
            {"value": ToolType.MCP.value, "label": "MCP工具"},
            {"value": ToolType.WORKFLOW.value, "label": "工作流工具"},
        ],
        msg="获取工具类型成功"
    )


@router.get("/enums/status", summary="获取工具状态枚举", response_model=ApiResponse)
@exempt("枚举字典：不读业务数据，不属菜单权限")
def get_tool_status():
    """Get the tool-status enum"""
    return success(data=ToolStatus.get_all_statuses_with_labels(), msg="获取工具状态成功")


@router.get("/auth/types", summary="获取认证类型枚举", response_model=ApiResponse)
@exempt("枚举字典：不读业务数据，不属菜单权限")
def get_auth_types():
    """Get the auth-type enum"""
    return success(data=AuthType.get_all_types_with_labels(), msg="获取认证类型成功")
