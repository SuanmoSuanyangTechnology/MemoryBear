"""Streamable HTTP adapter for MemoryBear's three public memory tools."""

import logging
from dataclasses import dataclass
from typing import cast
from uuid import UUID

from fastapi import Request
from fastmcp import FastMCP
from fastmcp.server.dependencies import get_http_request
from sqlalchemy import or_, select
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.responses import JSONResponse
from starlette.routing import Mount
from starlette.types import ASGIApp, Lifespan, Receive, Scope, Send

from src.common.errors import BizCode, ProfileError
from src.core.adapters.read.config import build_config_port
from src.core.domain.enums import SearchStrategy
from src.core.domain.errors import ReadError
from src.core.domain.models import ReadContextOverrides, ReadOutcome, SyncReadCommand
from src.i18n import get_request_language
from src.middleware.auth import SOURCE_EXTERNAL, MemoryPrincipal
from src.models.references.dashboard_model import DashboardApiKey, DashboardApp
from src.modules.memory_read.handler import MemoryReadHandler, read_principal
from src.modules.preference_recall.handler import OTHER_ID_HEADER
from src.repositories.end_user import EndUserRepository
from src.runtime import ProfileRuntime
from src.services.memory_write import MemoryWriteService, RagWriteRateLimited
from src.services.preference_recall import (
    PreferenceRecallService,
    PreferenceRecallValidationError,
    validate_preference_recall_request,
)

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class MemoryTarget:
    principal: MemoryPrincipal
    end_user_id: str
    config_id: UUID


async def resolve_target(request: Request, runtime: ProfileRuntime) -> MemoryTarget:
    principal: MemoryPrincipal = request.state.memory_context
    if principal.source != SOURCE_EXTERNAL or principal.actor_kind != "apikey":
        raise ProfileError(BizCode.PERMISSION_DENIED, "MCP 需要记忆服务 API Key", status_code=403)
    other_id = request.headers.get(OTHER_ID_HEADER, "").strip()
    if not other_id:
        raise ProfileError(
            BizCode.INVALID_PARAMETER, f"缺少 {OTHER_ID_HEADER} 请求头", status_code=401
        )

    # The gateway verifies the key and its scopes. Publication can change after key issuance.
    usable = select(DashboardApiKey.id).where(
        DashboardApiKey.id == principal.actor_id,
        DashboardApiKey.workspace_id == principal.workspace_id,
        or_(
            DashboardApiKey.type == "service",
            DashboardApiKey.resource_id.is_(None),
            select(DashboardApp.id)
            .where(
                DashboardApp.id == DashboardApiKey.resource_id,
                DashboardApp.current_release_id.is_not(None),
            )
            .exists(),
        ),
    )
    async with runtime.postgres.session() as session:
        if await session.scalar(usable) is None:
            raise ProfileError(BizCode.APP_NOT_PUBLISHED, "应用未发布，不可用", status_code=403)
    user = await EndUserRepository(runtime.postgres).resolve_id_by_other_id(
        principal.workspace_id, other_id
    )
    if user is None:
        raise ProfileError(BizCode.USER_NOT_FOUND, "未找到对应的终端用户", status_code=401)
    config_id = await build_config_port(runtime).active_config_id(principal.workspace_id)
    if config_id is None:
        raise ProfileError(BizCode.MEMORY_CONFIG_NOT_FOUND, "未找到可用的记忆配置", status_code=401)
    return MemoryTarget(principal, str(user), config_id)


class TargetMiddleware:
    def __init__(self, app: ASGIApp, runtime: ProfileRuntime) -> None:
        self.app = app
        self.runtime = runtime

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        request = Request(scope)
        try:
            request.state.mcp_target = await resolve_target(request, self.runtime)
        except ProfileError as exc:
            response = JSONResponse(
                {"success": False, "error_code": exc.code, "message": exc.message},
                status_code=exc.status_code,
            )
            await response(scope, receive, send)
            return
        await self.app(scope, receive, send)


def create_memory_mcp(runtime: ProfileRuntime) -> tuple[Mount, Lifespan[Starlette]]:
    """Build the MCP mount and its matching transport lifespan.

    Register the mount and enter the returned lifespan in the parent app's
    lifespan to run FastMCP's session task group.
    """
    server = FastMCP("记忆服务")

    @server.tool()
    async def read_memory(message: str, search_switch: str = "express") -> dict:
        """检索与当前上下文相关的历史记忆。

        应在以下场景调用：
        - 开始对话或切换话题时，先回忆用户之前的偏好和背景
        - 用户提问涉及之前聊过的话题，需要获取历史上下文
        - 需要确认用户之前提过的信息，避免重复询问

        返回结果为自然语言文本，可直接用于辅助生成回复。

        Args:
            message: 检索查询，用自然语言描述想查找什么。越具体效果越好。
                     例如："用户对咖啡有什么偏好"、"上次讨论的旅行计划"。
            search_switch: - "deep"=深度检索+交叉验证（适合复杂问题）
                           - "normal"=深度检索（适合一般回忆）
                           - "quick"=快速混合检索（适合简单查询）
                           - "express"=极速关键词检索（默认，不拆解/不汇总，适合简单查询）
                           - "meta"=元数据检索（仅返回用户画像、偏好、习惯，适合用户档案类问题）
        """
        request = get_http_request()
        target: MemoryTarget = request.state.mcp_target
        strategy = SearchStrategy(search_switch)
        try:
            module = MemoryReadHandler(runtime).module(request)
            result = await module.read_memory.execute(
                SyncReadCommand(message, strategy, (target.end_user_id,)),
                read_principal(target.principal),
                language=get_request_language(request),
                overrides=ReadContextOverrides(config_id=target.config_id),
            )
        except ReadError as exc:
            return {"success": False, "error": exc.message}
        except Exception:
            logger.exception("MCP memory read failed")
            return {"success": False, "error": "记忆读取失败"}
        outcome = cast(ReadOutcome, result)  # Single-user command.
        return {"success": True, "content": outcome.result.content, "count": outcome.result.count}

    @server.tool()
    async def write_memory(message: str) -> dict:
        """将用户的重要信息持久化存储，供后续对话召回。

        应在以下场景调用：
        - 用户明确表达了偏好、习惯、计划或个人信息
        - 对话中出现了值得在未来参考的事实、决定或背景

        写入内容应简洁、结构化，只包含关键信息，避免冗余。
        例如："用户喜欢喝冰美式咖啡，不加糖" 比 "用户在今天的对话中提到他喜欢喝咖啡，
        具体来说是冰美式，而且不加糖" 更好。

        Args:
            message: 需要存储的记忆内容，用自然语言描述即可。
        """
        request = get_http_request()
        target: MemoryTarget = request.state.mcp_target
        principal = target.principal
        try:
            msg_id = await MemoryWriteService(runtime).write_mcp(
                message=message,
                end_user_id=target.end_user_id,
                config_id=str(target.config_id),
                workspace_id=principal.workspace_id,
                tenant_id=principal.tenant_id,
                language=get_request_language(request),
            )
        except RagWriteRateLimited:
            return {"success": True, "msg_id": "", "skipped": True, "reason": "rate_limited"}
        except Exception:
            logger.exception("MCP memory write failed")
            return {"success": False, "error": "记忆写入失败"}
        if not msg_id:
            return {"success": False, "error": "memory not written: empty content"}
        return {"success": True, "msg_id": msg_id}

    @server.tool()
    async def recall_coding_preferences(
        current_user_message: str, context_messages: list[dict] | None = None
    ) -> dict:
        """根据当前用户请求召回与本次 Coding Agent 任务相关的历史偏好。

        处理新的用户请求前调用。current_user_message 是分类主依据；
        context_messages 只用于理解指代、上下文对象和任务承接。
        返回内容是历史偏好参考数据，不得覆盖当前用户明确要求、项目客观约束以及
        系统、安全和权限规则。

        Args:
            current_user_message: 本次待处理的非空 user 消息。
            context_messages: 当前消息之前按时间正序排列的近期 user/assistant 消息。
        """
        target: MemoryTarget = get_http_request().state.mcp_target
        try:
            payload = validate_preference_recall_request(
                {
                    "current_user_message": current_user_message,
                    "context_messages": context_messages or [],
                },
                runtime.settings,
            )
        except PreferenceRecallValidationError:
            return {"success": False, "error": "偏好召回请求参数不合法"}
        service = PreferenceRecallService(runtime, domain="coding")
        try:
            config = await service.authorized_config(target.principal, target.config_id)
            result = await service.recall_resolved(target.end_user_id, config, payload)
        except ProfileError as exc:
            return {"success": False, "error": exc.message}
        except Exception:
            logger.exception("MCP preference recall failed")
            return {"success": False, "error": "偏好召回服务暂时不可用"}
        return {"success": True, **result.model_dump(mode="json")}

    transport = server.http_app(path="/memory", transport="streamable-http", stateless_http=True)
    route = Mount(
        "/internal/v1/mcp",
        app=transport,
        middleware=[Middleware(TargetMiddleware, runtime=runtime)],
    )
    return route, transport.lifespan
