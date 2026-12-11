"""MCP Streamable-HTTP resource bridge.

The worker mounts this bridge as a session-level MCP server. Every request is
authenticated with the same ``dshr_`` token the model facade receives, so the
bridge resolves the binding row from the token claims (never from request
bodies) and proxies resource calls to the application service, which performs
the final snapshot allow-list checks.

Builder-claimed tokens additionally expose the management tool group used by
the in-product creation assistant; those tools relay to the application
service builder-plane endpoints and cannot approve applications themselves.
"""

from __future__ import annotations

import json
import logging
from typing import Any

from ..config import AgentRuntimeSettings
from ..db import DatabaseManager
from ..errors import BizCode, BusinessException
from ..models.runtime_session import RuntimeSession
from ..repositories.runtime_session_repository import RuntimeSessionRepository
from .app_service_client import AppServiceClient
from .model_token import ModelTokenClaims
from .session_service import Principal

logger = logging.getLogger(__name__)

SUPPORTED_PROTOCOL_VERSIONS = ("2024-11-05", "2025-03-26", "2025-06-18")
DEFAULT_PROTOCOL_VERSION = "2025-03-26"

_TOOL_DEFINITIONS_BASE: list[dict[str, Any]] = [
    {
        "name": "mb_execute_tool",
        "description": "执行当前应用已绑定的 MemoryBear 工具。tool_id 必须是应用快照中启用的工具。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "tool_id": {"type": "string", "description": "工具 ID"},
                "parameters": {
                    "type": "object",
                    "description": "工具入参（键值对）",
                    "additionalProperties": True,
                },
            },
            "required": ["tool_id"],
        },
    },
    {
        "name": "mb_search_knowledge",
        "description": "在当前应用绑定的知识库中检索，返回相关文本片段与来源。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "检索问题"},
                "top_k": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "required": ["query"],
        },
    },
    {
        "name": "mb_recall_memory",
        "description": "读取当前用户/会话的长期记忆。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "记忆检索问题"},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
            },
            "required": ["query"],
        },
    },
    {
        "name": "mb_ingest_memory",
        "description": "把本轮对话中值得长期保留的信息写入记忆（仅当应用启用了记忆写入）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "messages": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "role": {"type": "string"},
                            "content": {"type": "string"},
                        },
                        "required": ["role", "content"],
                    },
                }
            },
            "required": ["messages"],
        },
    },
]

_TOOL_DEFINITIONS_BUILDER: list[dict[str, Any]] = [
    {
        "name": "mb_builder_create_app",
        "description": "创建一个新的 dsh_agent 草稿应用（创建者为当前用户）。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string"},
                "description": {"type": "string"},
                "icon": {"type": "string"},
            },
            "required": ["name"],
        },
    },
    {
        "name": "mb_builder_update_config",
        "description": "更新草稿应用配置。只提交需要变更的字段。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_id": {"type": "string"},
                "system_prompt": {"type": "string"},
                "model_config_id": {"type": "string"},
                "tool_ids": {"type": "array", "items": {"type": "string"}},
                "skill_ids": {"type": "array", "items": {"type": "string"}},
                "kb_ids": {"type": "array", "items": {"type": "string"}},
                "memory_enabled": {"type": "boolean"},
            },
            "required": ["app_id"],
        },
    },
    {
        "name": "mb_builder_get_app",
        "description": "读取草稿应用配置与评审状态。",
        "inputSchema": {
            "type": "object",
            "properties": {"app_id": {"type": "string"}},
            "required": ["app_id"],
        },
    },
    {
        "name": "mb_builder_test_run",
        "description": "对草稿应用做一次非流式试运行，返回助手回复摘要。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_id": {"type": "string"},
                "message": {"type": "string"},
            },
            "required": ["app_id", "message"],
        },
    },
    {
        "name": "mb_builder_evaluate",
        "description": "触发草稿评估（规则校验 + LLM 评分），返回得分与明细。",
        "inputSchema": {
            "type": "object",
            "properties": {"app_id": {"type": "string"}},
            "required": ["app_id"],
        },
    },
    {
        "name": "mb_builder_submit_review",
        "description": "评估通过后提交人工审核。",
        "inputSchema": {
            "type": "object",
            "properties": {
                "app_id": {"type": "string"},
                "notes": {"type": "string"},
            },
            "required": ["app_id"],
        },
    },
]


class McpBridgeService:
    def __init__(
        self,
        settings: AgentRuntimeSettings,
        database: DatabaseManager,
        apps: AppServiceClient,
    ) -> None:
        del settings
        self._database = database
        self._apps = apps

    # ------------------------------------------------------------ JSON-RPC

    async def handle(
        self, claims: ModelTokenClaims, payload: Any
    ) -> tuple[int, dict[str, Any] | None]:
        if not isinstance(payload, dict):
            return 400, _rpc_error(None, -32600, "Invalid Request")
        method = payload.get("method")
        request_id = payload.get("id")
        if not isinstance(method, str):
            return 400, _rpc_error(request_id, -32600, "Invalid Request")
        if "id" not in payload:
            # Notifications (initialized/cancelled/...) carry no response.
            return 202, None
        try:
            if method == "initialize":
                return 200, _rpc_result(
                    request_id, self._initialize_result(payload.get("params"))
                )
            if method == "ping":
                return 200, _rpc_result(request_id, {})
            if method == "tools/list":
                return 200, _rpc_result(
                    request_id,
                    {
                        "tools": _TOOL_DEFINITIONS_BASE
                        + (_TOOL_DEFINITIONS_BUILDER if claims.builder else [])
                    },
                )
            if method == "tools/call":
                return 200, _rpc_result(
                    request_id, await self._call_tool(claims, payload.get("params"))
                )
            return 200, _rpc_error(request_id, -32601, f"Method not found: {method}")
        except BusinessException as exc:
            return 200, _rpc_result(
                request_id,
                _tool_error(f"{exc.code}: {exc.message}"),
            )
        except Exception as exc:  # noqa: BLE001 - bridge must answer the tool call
            logger.warning("mcp bridge tool call failed error=%s", exc)
            return 200, _rpc_result(
                request_id, _tool_error(f"mcp bridge internal error: {exc}")
            )

    @staticmethod
    def _initialize_result(params: Any) -> dict[str, Any]:
        requested = params.get("protocolVersion") if isinstance(params, dict) else None
        version = (
            requested
            if requested in SUPPORTED_PROTOCOL_VERSIONS
            else DEFAULT_PROTOCOL_VERSION
        )
        return {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "memorybear-resource-bridge", "version": "0.1.0"},
        }

    # ---------------------------------------------------------- tool calls

    async def _call_tool(
        self, claims: ModelTokenClaims, params: Any
    ) -> dict[str, Any]:
        if not isinstance(params, dict):
            return _tool_error("tools/call requires params")
        name = params.get("name")
        arguments = params.get("arguments")
        if not isinstance(name, str) or not name:
            return _tool_error("tools/call requires a tool name")
        if not isinstance(arguments, dict):
            arguments = {}
        row = await self._load_binding(claims)
        principal = Principal(
            user_id=row.user_id,
            tenant_id=row.tenant_id,
            workspace_id=row.workspace_id,
        )
        conversation_id = row.external_key
        release_key = row.app_release_id

        if name == "mb_execute_tool":
            tool_id = _require_str(arguments, "tool_id")
            parameters = arguments.get("parameters")
            data = await self._apps.execute_tool(
                principal,
                _require_app_id(row),
                tool_id=tool_id,
                parameters=parameters if isinstance(parameters, dict) else {},
                conversation_id=conversation_id,
                release_key=release_key,
            )
            return _tool_result(data)
        if name == "mb_search_knowledge":
            query = _require_str(arguments, "query")
            top_k = arguments.get("top_k")
            data = await self._apps.search_knowledge(
                principal,
                _require_app_id(row),
                query=query,
                top_k=top_k if isinstance(top_k, int) else None,
                release_key=release_key,
            )
            return _tool_result(data)
        if name == "mb_recall_memory":
            query = _require_str(arguments, "query")
            limit = arguments.get("limit")
            data = await self._apps.recall_memory(
                principal,
                _require_app_id(row),
                query=query,
                limit=limit if isinstance(limit, int) else None,
                conversation_id=conversation_id,
                release_key=release_key,
            )
            return _tool_result(data)
        if name == "mb_ingest_memory":
            messages = arguments.get("messages")
            if not isinstance(messages, list) or not messages:
                return _tool_error("messages must be a non-empty list")
            data = await self._apps.ingest_memory(
                principal,
                _require_app_id(row),
                messages=[m for m in messages if isinstance(m, dict)],
                conversation_id=conversation_id,
                release_key=release_key,
            )
            return _tool_result(data)

        if not claims.builder:
            return _tool_error(f"unknown tool: {name}")
        return await self._call_builder_tool(principal, name, arguments)

    async def _call_builder_tool(
        self, principal: Principal, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        if name == "mb_builder_create_app":
            app_name = _require_str(arguments, "name")
            payload = {
                "name": app_name,
                "type": "dsh_agent",
                "description": str(arguments.get("description") or ""),
            }
            if arguments.get("icon"):
                payload["icon"] = str(arguments["icon"])
            data = await self._apps.call(
                principal, "POST", "/internal/v1/dsh-agents/drafts", json=payload
            )
            return _tool_result(data)
        if name == "mb_builder_update_config":
            app_id = _require_str(arguments, "app_id")
            payload = {
                key: arguments[key]
                for key in (
                    "system_prompt",
                    "model_config_id",
                    "tool_ids",
                    "skill_ids",
                    "kb_ids",
                    "memory_enabled",
                )
                if key in arguments
            }
            data = await self._apps.call(
                principal,
                "PUT",
                f"/internal/v1/dsh-agents/{app_id}/draft-config",
                json=payload,
            )
            return _tool_result(data)
        if name == "mb_builder_get_app":
            app_id = _require_str(arguments, "app_id")
            data = await self._apps.call(
                principal, "GET", f"/internal/v1/dsh-agents/{app_id}/draft"
            )
            return _tool_result(data)
        if name == "mb_builder_test_run":
            app_id = _require_str(arguments, "app_id")
            message = _require_str(arguments, "message")
            data = await self._apps.call(
                principal,
                "POST",
                f"/internal/v1/dsh-agents/{app_id}/test-run",
                json={"message": message},
            )
            return _tool_result(data)
        if name == "mb_builder_evaluate":
            app_id = _require_str(arguments, "app_id")
            data = await self._apps.call(
                principal,
                "POST",
                f"/internal/v1/dsh-agents/{app_id}/evaluations",
            )
            return _tool_result(data)
        if name == "mb_builder_submit_review":
            app_id = _require_str(arguments, "app_id")
            payload = {"notes": str(arguments.get("notes") or "")}
            data = await self._apps.call(
                principal,
                "POST",
                f"/internal/v1/dsh-agents/{app_id}/review/submit",
                json=payload,
            )
            return _tool_result(data)
        return _tool_error(f"unknown tool: {name}")

    # ------------------------------------------------------------- internal

    async def _load_binding(self, claims: ModelTokenClaims) -> RuntimeSession:
        async with self._database.async_session() as db:
            row = await RuntimeSessionRepository(db).get_by_id(
                claims.runtime_session_id
            )
        if (
            row is None
            or row.tenant_id != claims.tenant_id
            or row.workspace_id != claims.workspace_id
            or row.user_id != claims.user_id
        ):
            raise BusinessException(
                "runtime session binding not found", BizCode.RUNTIME_SESSION_NOT_FOUND
            )
        is_builder = row.target_type == "builder"
        if claims.builder != is_builder:
            raise BusinessException(
                "token binding does not match the session", BizCode.RUNTIME_RESOURCE_FORBIDDEN
            )
        if claims.app_id and row.app_id != claims.app_id:
            raise BusinessException(
                "token binding does not match the session", BizCode.RUNTIME_RESOURCE_FORBIDDEN
            )
        return row


def _require_app_id(row: RuntimeSession) -> str:
    if not row.app_id:
        raise BusinessException(
            "session is not bound to an application",
            BizCode.RUNTIME_RESOURCE_FORBIDDEN,
        )
    return row.app_id


def _require_str(arguments: dict[str, Any], key: str) -> str:
    value = arguments.get(key)
    if not isinstance(value, str) or not value:
        raise BusinessException(
            f"argument {key} is required", BizCode.INVALID_PARAMETER
        )
    return value


def _rpc_result(request_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _rpc_error(request_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": request_id, "error": {"code": code, "message": message}}


def _tool_result(data: Any) -> dict[str, Any]:
    text = data if isinstance(data, str) else json.dumps(data, ensure_ascii=False)
    return {"content": [{"type": "text", "text": text}], "isError": False}


def _tool_error(message: str) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": message}], "isError": True}


__all__ = [
    "DEFAULT_PROTOCOL_VERSION",
    "McpBridgeService",
    "SUPPORTED_PROTOCOL_VERSIONS",
]
