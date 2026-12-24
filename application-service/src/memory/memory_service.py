"""Delegating facade for the long-term memory entry point.

Long-term memory reads and both ingestion channels (workflow-node and
agent-turn) run inside memory-profile through its app-service callbacks. They
go over the internal network (never through the gateway) so memory state keeps
exactly one writer per path. An unconfigured channel fails closed with a clear
``BusinessException`` instead of silently degrading, so memory-dependent runs
fail visibly rather than losing memory without a trace.

``create_long_term_memory_tool`` keeps the host contract for disabled configs
(returns ``None`` when memory is off or no end user is given), and the tool
name / description / argument schema / result strings mirror the monolith so
LLM behavior stays identical.
"""

from __future__ import annotations

import logging
import uuid
from typing import Any

from observability_core.trace import get_trace_id
from pydantic import BaseModel, Field

from ..db import get_async_db_context
from ..errors import BizCode, BusinessException, coerce_code
from ..integrations.memory_profile import (
    MemoryProfileProtocolError,
    MemoryProfileUnavailableError,
    get_memory_profile_client,
)
from ..repositories.tool_repository import ToolRepository
from .enums import SearchStrategy

logger = logging.getLogger(__name__)

_READ_UNAVAILABLE_MESSAGE = (
    "Long-term memory reads are served by memory-profile and its channel is "
    "not configured (MEMORY_PROFILE_BASE_URL); disable memory for this run"
)

_INGEST_AGENT_UNAVAILABLE_MESSAGE = (
    "Agent memory ingestion is served by memory-profile and its channel is "
    "not configured (MEMORY_PROFILE_BASE_URL); disable memory for this run"
)

_INGEST_WORKFLOW_UNAVAILABLE_MESSAGE = (
    "Workflow memory ingestion is served by memory-profile and its channel is "
    "not configured (MEMORY_PROFILE_BASE_URL); disable memory for this run"
)

_IDENTITY_MESSAGE = (
    "Memory calls need the end-user and workspace to resolve a full internal "
    "principal and the workspace tenant; unable to build it for this run"
)


class LongTermMemoryInput(BaseModel):
    """长期记忆工具输入参数"""

    question: str = Field(
        description="经过优化重写的查询问题。请将用户的原始问题重写为更合适的检索形式，包含关键词，上下文和具体描述，注意错词检查并且改写")
    search_mode: str = Field(
        default="express",
        description="检索模式（默认为 express）。"
                    "deep=深度检索：拆解复杂问题并做关系(图)检索，返回汇总答案，适合复杂/关系类问题；"
                    "normal=普通检索：拆解问题做混合检索，返回汇总答案，适合一般性问题；"
                    "quick=快速检索：单次混合检索直接返回原始数据(不拆解/不汇总)，需自行据此推断，适合简单查询或需要原始证据；"
                    "express=极速检索：单次关键词检索直接返回原始数据(不拆解/不汇总)，需自行据此推断，适合简单查询或需要原始证据；"
                    "meta=元数据检索：仅返回用户画像、偏好、习惯等元数据，不做图检索，适合'我的偏好是什么'、'我是什么职业'等用户档案类问题。"
    )


class RagLongTermMemoryInput(LongTermMemoryInput):
    """长期记忆工具输入参数（RAG 空间，仅对话检索）"""

    search_mode: str = Field(
        default="express",
        description="检索模式（默认为 express），均从历史对话中检索。"
                    "normal=普通检索：拆解问题做混合检索，返回汇总答案，适合一般性问题；"
                    "quick=快速检索：单次混合检索直接返回原始数据(不拆解/不汇总)，需自行据此推断，适合简单查询或需要原始证据；"
                    "express=极速检索：单次关键词检索直接返回原始数据(不拆解/不汇总)，需自行据此推断，适合简单查询或需要原始证据。",
    )


class _MemoryRecord:
    """Read-result item wrapper whose ``model_dump`` matches the host model."""

    __slots__ = ("_payload",)

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def model_dump(self) -> dict[str, Any]:
        return dict(self._payload)


class _MemorySearchResult:
    """Subset of the host ``MemorySearchResult`` consumed by callers here."""

    __slots__ = ("content", "memories")

    def __init__(self, content: str, memories: list[dict[str, Any]]) -> None:
        self.content = content
        self.memories = [_MemoryRecord(item) for item in memories]


async def _workspace_tenant_id(workspace_id: uuid.UUID) -> uuid.UUID | None:
    """Resolve the workspace's tenant through the shared cached lookup."""

    async with get_async_db_context() as db:
        return await ToolRepository.get_tenant_id_by_workspace_id_async(
            db, str(workspace_id)
        )


async def resolve_internal_identity(
        end_user_id: str, workspace_id: str | None
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """Build the full internal principal memory-profile's direct mode demands.

    Runtime-plane memory calls run without an inbound request, so the end user
    acts as the caller, the tenant comes from the workspace, and every
    identity must be a UUID; any missing or malformed identity fails the call
    closed.
    """

    try:
        actor_id = uuid.UUID(str(end_user_id))
        workspace_uuid = uuid.UUID(str(workspace_id))
    except (TypeError, ValueError) as exc:
        raise BusinessException(
            _IDENTITY_MESSAGE, code=BizCode.SERVICE_UNAVAILABLE
        ) from exc
    try:
        tenant_id = await _workspace_tenant_id(workspace_uuid)
    except Exception as exc:  # noqa: BLE001 - a failed lookup must fail the call closed
        raise BusinessException(
            _IDENTITY_MESSAGE, code=BizCode.SERVICE_UNAVAILABLE
        ) from exc
    if tenant_id is None:
        raise BusinessException(
            _IDENTITY_MESSAGE, code=BizCode.SERVICE_UNAVAILABLE
        )
    return actor_id, tenant_id, workspace_uuid


class MemoryService:
    """Monolith-compatible facade over memory-profile reads and ingestion."""

    def __init__(
            self,
            *,
            config_id: Any,
            end_user_id: str,
            workspace_id: Any,
            storage_type: str,
            user_rag_memory_id: str | None,
            conversation_id: str | None,
            language: str,
            draft: bool,
            app_id: Any | None = None,
    ) -> None:
        self._config_id = str(config_id) if config_id else None
        self._end_user_id = end_user_id
        self._workspace_id = str(workspace_id) if workspace_id else None
        self._app_id = str(app_id) if app_id else None
        self._storage_type = storage_type
        self._user_rag_memory_id = user_rag_memory_id
        self._conversation_id = conversation_id
        self._language = language
        self._draft = draft

    @classmethod
    async def create(
            cls,
            config_id,
            end_user_id: str,
            workspace_id: str | None = None,
            storage_type: str = "neo4j",
            user_rag_memory_id: str | None = None,
            conversation_id: str | None = None,
            language: str = "zh",
            draft: bool = False,
            app_id: Any | None = None,
    ) -> MemoryService:
        """Build the delegation handle; no upstream call happens here."""

        return cls(
            config_id=config_id,
            end_user_id=end_user_id,
            workspace_id=workspace_id,
            storage_type=storage_type,
            user_rag_memory_id=user_rag_memory_id,
            conversation_id=conversation_id,
            language=language,
            draft=draft,
            app_id=app_id,
        )

    async def read(
            self,
            query: str,
            search_switch,
            history: list | None = None,
            limit: int | None = None,
            includes: list | None = None,
            skip_summary: bool = False,
            enable_rerank: bool = False,
            record_display: bool = False,
    ) -> _MemorySearchResult:
        client = get_memory_profile_client()
        if client is None or not client.configured:
            raise BusinessException(
                _READ_UNAVAILABLE_MESSAGE, code=BizCode.SERVICE_UNAVAILABLE
            )
        actor_id, tenant_id, workspace_uuid = await resolve_internal_identity(
            self._end_user_id, self._workspace_id
        )
        try:
            envelope = await client.read_app_service_memory(
                payload={
                    "end_user_id": self._end_user_id,
                    "query": query,
                    "search_switch": str(search_switch),
                    "config_id": self._config_id,
                    "history": history or [],
                    **({"limit": limit} if limit is not None else {}),
                    "includes": [str(item) for item in includes] if includes else None,
                    "skip_summary": skip_summary,
                    "enable_rerank": enable_rerank,
                    "record_display": record_display,
                    "storage_type": self._storage_type,
                    "user_rag_memory_id": self._user_rag_memory_id or "",
                    "conversation_id": self._conversation_id,
                    "language": self._language,
                    "draft": self._draft,
                    "app_id": self._app_id,
                },
                workspace_id=workspace_uuid,
                tenant_id=tenant_id,
                actor_id=actor_id,
                trace_id=get_trace_id() or uuid.uuid4().hex,
            )
        except MemoryProfileUnavailableError as exc:
            raise BusinessException(
                f"forward to memory API failed: {exc}",
                code=BizCode.SERVICE_UNAVAILABLE,
            ) from exc
        except MemoryProfileProtocolError as exc:
            raise BusinessException(
                str(exc), code=BizCode.INTERNAL_ERROR
            ) from exc
        if envelope.get("code") != 0:
            detail = envelope.get("msg") or envelope.get("error")
            raise BusinessException(
                str(detail or "memory API rejected the request"),
                code=coerce_code(envelope.get("code")),
            )
        data = envelope.get("data") if isinstance(envelope.get("data"), dict) else {}
        return _MemorySearchResult(
            content=str(data.get("content") or ""),
            memories=list(data.get("memories") or []),
        )

    @staticmethod
    async def ingest_workflow_messages(
        messages: list,
        conversation_id: str,
        end_user_id: str,
        config_id: str,
        workspace_id: str,
        language: str = "zh",
        storage_type: str = "neo4j",
        user_rag_memory_id: str = "",
    ) -> None:
        """Forward one workflow node's message batch to memory-profile's ingest route.

        The batch keeps the node's rendered role/content/files shape; the
        endpoint rebuilds the host message objects and owns the write locks and
        derived artifacts, the same posture as the agent-turn callback. Rows the
        endpoint rejects (blank content, a role other than user/assistant) are
        dropped here first: the monolith write pipeline persisted and memorized
        nothing for them and never failed the node, so an all-dropped batch
        stays a successful no-op.
        """

        forward = [
            message
            for message in messages or []
            if str(message.get("role") or "").lower() in ("user", "assistant")
            and str(message.get("content") or "").strip()
        ]
        if not forward:
            return

        client = get_memory_profile_client()
        if client is None or not client.configured:
            raise BusinessException(
                _INGEST_WORKFLOW_UNAVAILABLE_MESSAGE,
                code=BizCode.SERVICE_UNAVAILABLE,
            )
        actor_id, tenant_id, workspace_uuid = await resolve_internal_identity(
            end_user_id, workspace_id or None
        )
        try:
            envelope = await client.ingest_workflow(
                payload={
                    "messages": forward,
                    "conversation_id": conversation_id,
                    "end_user_id": end_user_id,
                    "config_id": str(config_id) if config_id else "",
                    "language": language,
                    "storage_type": storage_type,
                    "user_rag_memory_id": user_rag_memory_id,
                },
                workspace_id=workspace_uuid,
                tenant_id=tenant_id,
                actor_id=actor_id,
                trace_id=get_trace_id() or uuid.uuid4().hex,
            )
        except MemoryProfileUnavailableError as exc:
            raise BusinessException(
                f"forward to memory API failed: {exc}",
                code=BizCode.SERVICE_UNAVAILABLE,
            ) from exc
        except MemoryProfileProtocolError as exc:
            raise BusinessException(
                str(exc), code=BizCode.INTERNAL_ERROR
            ) from exc
        if envelope.get("code") != 0:
            detail = envelope.get("msg") or envelope.get("error")
            raise BusinessException(
                str(detail or "memory API rejected the request"),
                code=coerce_code(envelope.get("code")),
            )

    @staticmethod
    async def ingest_agent_messages(
        conversation_id: str,
        messages: list,
        app_id: str,
        config_id: str = "",
        workspace_id: str = "",
        end_user_id: str = "",
        language: str = "zh",
        storage_type: str = "neo4j",
        user_rag_memory_id: str = "",
    ) -> None:
        """Forward one same-turn message batch to memory-profile's ingest route.

        The batch keeps the user + assistant pair together so the pipeline
        assigns consecutive sequence numbers in order. Message objects carry
        the host attribute set (``id`` / ``role`` / ``content`` /
        ``created_at`` / ``meta_data`` / ``should_memorize``) and are
        serialized to JSON; the endpoint rebuilds them with the same types.
        """

        client = get_memory_profile_client()
        if client is None or not client.configured:
            raise BusinessException(
                _INGEST_AGENT_UNAVAILABLE_MESSAGE, code=BizCode.SERVICE_UNAVAILABLE
            )
        actor_id, tenant_id, workspace_uuid = await resolve_internal_identity(
            end_user_id, workspace_id or None
        )
        payload_messages = []
        for message in messages:
            created_at = getattr(message, "created_at", None)
            payload_messages.append({
                "id": str(message.id) if getattr(message, "id", None) else None,
                "role": str(getattr(message, "role", "")),
                "content": str(getattr(message, "content", "") or ""),
                "meta_data": getattr(message, "meta_data", None),
                "created_at": created_at.isoformat() if created_at else None,
                "should_memorize": bool(getattr(message, "should_memorize", True)),
            })
        try:
            envelope = await client.ingest_agent(
                payload={
                    "messages": payload_messages,
                    "conversation_id": conversation_id,
                    "app_id": app_id,
                    "config_id": str(config_id) if config_id else "",
                    "end_user_id": end_user_id,
                    "language": language,
                    "storage_type": storage_type,
                    "user_rag_memory_id": user_rag_memory_id,
                },
                workspace_id=workspace_uuid,
                tenant_id=tenant_id,
                actor_id=actor_id,
                trace_id=get_trace_id() or uuid.uuid4().hex,
            )
        except MemoryProfileUnavailableError as exc:
            raise BusinessException(
                f"forward to memory API failed: {exc}",
                code=BizCode.SERVICE_UNAVAILABLE,
            ) from exc
        except MemoryProfileProtocolError as exc:
            raise BusinessException(
                str(exc), code=BizCode.INTERNAL_ERROR
            ) from exc
        if envelope.get("code") != 0:
            detail = envelope.get("msg") or envelope.get("error")
            raise BusinessException(
                str(detail or "memory API rejected the request"),
                code=coerce_code(envelope.get("code")),
            )


def create_long_term_memory_tool(
        memory_config: dict[str, Any],
        end_user_id: str,
        workspace_id,
        storage_type: str | None = None,
        user_rag_memory_id: str | None = None,
        memory_name: str | None = None,
        config_id=None,
        db=None,
        app_id=None,
) -> Any | None:
    """Host-parity long-term memory tool factory; disabled memory yields no tool."""

    if not memory_config or not memory_config.get("enabled") or not end_user_id:
        return None

    from langchain.tools import tool

    logger.info(
        "Creating long-term memory tool: end_user_id=%s, workspace_id=%s, "
        "config_id=%s, storage_type=%s",
        end_user_id,
        workspace_id,
        config_id,
        storage_type,
    )

    tool_input_schema = (
        RagLongTermMemoryInput if storage_type == "rag" else LongTermMemoryInput
    )

    @tool(args_schema=tool_input_schema)
    async def long_term_memory(question: str, search_mode: str) -> str:
        """检索用户的历史记忆，用于了解其背景、偏好和过往对话。

        适用：用户询问历史/个人信息或偏好，或需基于历史上下文做个性化判断。
        不适用：寒暄、纯任务请求(写代码/翻译)、用户已给全信息、纯创作类任务。
        """
        try:
            memory_service = await MemoryService.create(
                config_id,
                end_user_id,
                workspace_id=workspace_id,
                storage_type=storage_type or "neo4j",
                user_rag_memory_id=user_rag_memory_id,
                app_id=app_id,
            )
            search_result = await memory_service.read(
                question,
                SearchStrategy(search_mode),
                record_display=True,
            )
            long_term_memory._tool_failed = False
            return f"检索到以下历史记忆：\n\n{search_result.content}"
        except Exception as e:
            long_term_memory._tool_failed = True
            logger.error(
                "长期记忆检索失败: %s", e, exc_info=True
            )
            return "记忆检索失败，请稍后重试。"

    long_term_memory._tool_meta = {
        "tool_type": "long_term_memory",
        "sources": [{"id": str(config_id), "name": memory_name or str(config_id)}],
    }
    return long_term_memory
