"""Request-scoped dependencies for internal Knowledge interfaces."""

from __future__ import annotations

from typing import Annotated
from uuid import UUID

from fastapi import Depends, Request
from pydantic import BaseModel, ValidationError

from ..application.runtime import ProcessRuntime
from ..errors import KnowledgeError
from .schemas.chunk import KnowledgeRetrievalSource


class Principal(BaseModel):
    """Authenticated caller identity forwarded by the API service."""

    actor_id: UUID
    actor_name: str | None = None
    tenant_id: UUID
    workspace_id: UUID


def get_runtime(request: Request) -> ProcessRuntime:
    """Return the process runtime owned by the current application."""

    return request.app.state.runtime


def _principal_from_headers(request: Request) -> Principal:
    """通道 2 兜底解析：老单体直连（已由中间件放行）按身份头解析。"""

    try:
        return Principal.model_validate(
            {
                "actor_id": request.headers.get("X-KB-Actor-ID"),
                "actor_name": request.headers.get("X-KB-Actor-Name"),
                "tenant_id": request.headers.get("X-KB-Tenant-ID"),
                "workspace_id": request.headers.get("X-KB-Workspace-ID"),
            }
        )
    except ValidationError as exc:
        raise KnowledgeError.from_code(
            "KB_PRINCIPAL_INVALID",
        ) from exc


async def get_principal(request: Request) -> Principal:
    """身份依赖：中间件验签结果优先（通道 1 claims 权威），否则按原头解析（通道 2）。

    路由签名不变：Depends(get_principal) 由 FastAPI 自动注入 Request。
    """

    principal = getattr(request.state, "principal", None)
    if isinstance(principal, Principal):
        return principal
    return _principal_from_headers(request)


async def get_optional_principal(request: Request) -> Principal | None:
    """Return the middleware principal or trusted identity-header fallback."""

    principal = getattr(request.state, "principal", None)
    if isinstance(principal, Principal):
        return principal
    values = (
        request.headers.get("X-KB-Actor-ID"),
        request.headers.get("X-KB-Tenant-ID"),
        request.headers.get("X-KB-Workspace-ID"),
        request.headers.get("X-KB-Actor-Name"),
    )
    if all(value is None for value in values):
        return None
    return _principal_from_headers(request)


async def require_knowledge_copy_principal(request: Request) -> Principal:
    """配置复制仅接受管理端来源和知识库认证中间件确认的身份。"""

    if not is_manager_request(request):
        raise KnowledgeError.from_code("KB_HTTP_FORBIDDEN")
    principal = getattr(request.state, "principal", None)
    if isinstance(principal, Principal):
        return principal
    if getattr(request.state, "kb_legacy_proxy_authenticated", False) is True:
        return _principal_from_headers(request)
    raise KnowledgeError.from_code("KB_HTTP_FORBIDDEN")


def _resolve_source_value(request: Request) -> str | None:
    """从两种传输方言解析调用方断言的来源。

    网关终止凭据后以通用 ``x-source`` 头注入面标识；单体代理与东西向内部调用方
    送 kb 专属 ``X-KB-Source``（还携带 workflow/agent 等业务来源）。优先网关面
    标识，回落到 kb 头。
    """

    return request.headers.get("X-Source") or request.headers.get("X-KB-Source")


async def get_source(request: Request) -> KnowledgeRetrievalSource:
    """解析调用方断言的业务来源（网关面标识或 kb 头）。"""

    value = _resolve_source_value(request)
    try:
        return KnowledgeRetrievalSource(value or KnowledgeRetrievalSource.GENERAL)
    except ValueError as exc:
        raise KnowledgeError.from_code(
            "KB_SOURCE_HEADER_INVALID",
        ) from exc


def manager_principal(
    principal: Annotated[Principal, Depends(get_principal)],
    source: Annotated[KnowledgeRetrievalSource, Depends(get_source)],
) -> Principal:
    if source != KnowledgeRetrievalSource.MANAGER_API:
        raise KnowledgeError.from_code("KB_HTTP_FORBIDDEN")
    return principal


def supports_qa_libraries(request: Request) -> bool:
    """问答库管理仅对管理端和对外 API 开放，条目操作仍要求管理端身份。"""
    return _resolve_source_value(request) in {
        KnowledgeRetrievalSource.MANAGER_API,
        KnowledgeRetrievalSource.EXTERNAL_API,
    }


def is_manager_request(request: Request) -> bool:
    return _resolve_source_value(request) == KnowledgeRetrievalSource.MANAGER_API


__all__ = [
    "Principal",
    "get_optional_principal",
    "get_principal",
    "get_runtime",
    "get_source",
    "is_manager_request",
    "supports_qa_libraries",
    "manager_principal",
    "require_knowledge_copy_principal",
]
