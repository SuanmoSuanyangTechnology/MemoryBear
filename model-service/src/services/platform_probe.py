"""已保存模型的试调使用请求主体和配置 ID，不预取平台凭据。"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, Literal
from uuid import UUID

from fastapi import Request

from ..api.dependencies import TENANT_ID_HEADER, WORKSPACE_ID_HEADER, InvokePrincipal
from ..errors import BizCode, BusinessException
from ..runtime import ProcessRuntime
from ..schemas.invoke_schema import (
    EmbeddingInvokeRequest,
    EmbeddingParams,
    LLMInvokeRequest,
    LLMParams,
    RerankInvokeRequest,
    RerankParams,
)
from .invoke_service import InvokeAttribution, invoke

TEST_DOCUMENTS = ("这是第一个文档", "这是第二个文档", "这是第三个文档")


@dataclass(frozen=True)
class ProbeContext:
    runtime: ProcessRuntime
    principal: InvokePrincipal
    mode: Literal["validation", "inspection"] = "validation"

    @classmethod
    def from_request(cls, request: Request, principal: InvokePrincipal) -> ProbeContext:
        runtime: ProcessRuntime = request.app.state.runtime
        # 网关声明与直连身份头不能互相覆盖，重复的身份头也必须一致。
        for header, expected in (
            (TENANT_ID_HEADER, principal.tenant_id),
            (WORKSPACE_ID_HEADER, principal.workspace_id),
        ):
            try:
                if any(UUID(value) != expected for value in request.headers.getlist(header)):
                    raise BusinessException("试调身份冲突", BizCode.FORBIDDEN)
            except ValueError as exc:
                raise BusinessException("试调身份无效", BizCode.FORBIDDEN) from exc
        if principal.source != "platform-inspection":
            return cls(runtime, principal)
        platform = runtime.model_runtime.platform
        tokens = request.headers.getlist("X-Internal-Token")
        if (
            principal.actor_id is not None
            or principal.workspace_id is not None
            or len(tokens) != 1
            or not platform.permits_inspection(principal.tenant_id, tokens[0])
        ):
            raise BusinessException("巡检身份无效", BizCode.FORBIDDEN)
        return cls(runtime, principal, "inspection")

    async def run(self, config_id: UUID, kind: str, message: str) -> dict[str, Any]:
        request: LLMInvokeRequest | EmbeddingInvokeRequest | RerankInvokeRequest
        if kind == "embedding":
            request = EmbeddingInvokeRequest(
                config_id=config_id,
                type="embedding",
                stream=False,
                params=EmbeddingParams(input=[message, "测试文本"]),
            )
        elif kind == "rerank":
            request = RerankInvokeRequest(
                config_id=config_id,
                type="rerank",
                stream=False,
                params=RerankParams(query=message, documents=list(TEST_DOCUMENTS), top_n=3),
            )
        else:
            request = LLMInvokeRequest(
                config_id=config_id,
                type="llm",
                stream=False,
                params=LLMParams(messages=[{"role": "user", "content": message}]),
            )
        runtime, principal = self.runtime, self.principal
        async with (
            asyncio.timeout(runtime.settings.model_validation_total_timeout),
            runtime.database.async_session() as db,
        ):
            outcome = await invoke(
                db,
                tenant_id=principal.tenant_id,
                request=request,
                attribution=InvokeAttribution(
                    source_service=principal.source or "model-service",
                    workspace_id=principal.workspace_id,
                ),
                platform=runtime.model_runtime.platform,
                client_pool=runtime.model_runtime.pool,
                first_result_timeout_s=runtime.settings.llm_timeout,
                probe=self.mode,
            )
        return outcome.data
