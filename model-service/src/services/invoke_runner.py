"""Invoke call planning: timeout tiers plus the facade call bound to one request.

The HTTP endpoint and the gRPC servicer share this module so both faces pick
the same tiers and hand the facade the same arguments. ``invoke_call`` is
resolved by the caller (the HTTP route keeps its module-level ``invoke`` name
patchable) rather than imported here.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from functools import partial
from typing import Any
from uuid import UUID

from observability_core.trace import get_trace_id
from redbear_model.bindings.client import Unavailable
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import ModelServiceSettings
from ..errors import BizCode, BusinessException
from ..schemas.invoke_schema import (
    ASRInvokeRequest,
    ImageInvokeRequest,
    InvokeRequestBody,
    LLMInvokeRequest,
    VideoInvokeRequest,
)
from .invoke_diagnostics import DiagnosticCall, InvokeDiagnostics
from .invoke_service import InvokeAttribution, InvokeFailure, InvokeOutcome

#: Bounded chunk queue: absorbs provider bursts without hiding a stalled
#: consumer (``put`` back-pressure propagates to the upstream provider).
CHUNK_QUEUE_MAXSIZE = 256

InvokeCall = Callable[[], Awaitable[InvokeOutcome]]


@dataclass(frozen=True)
class InvokePlan:
    """Zero-arg facade call plus its request-level timeout and chunk sink."""

    call: InvokeCall
    total_timeout_s: float
    chunk_sink: asyncio.Queue[dict[str, Any]] | None = None


def invoke_timeout_tiers(
    settings: ModelServiceSettings, request: InvokeRequestBody
) -> tuple[float, float]:
    """(first_result_s, total_s) by family: llm wide, media second-wide, structured short."""
    if isinstance(request, LLMInvokeRequest):
        return (
            settings.invoke_llm_first_result_timeout_s,
            settings.invoke_llm_total_timeout_s,
        )
    if isinstance(request, (ASRInvokeRequest, ImageInvokeRequest, VideoInvokeRequest)):
        return (
            settings.invoke_media_first_result_timeout_s,
            settings.invoke_media_total_timeout_s,
        )
    return settings.invoke_first_result_timeout_s, settings.invoke_total_timeout_s


async def _invoke(call: InvokeCall) -> InvokeOutcome:
    try:
        return await call()
    except Unavailable as exc:
        raise InvokeFailure(
            code=BizCode.SERVICE_UNAVAILABLE, message="引用服务不可用，请稍后重试", http_status=503
        ) from exc
    except BusinessException as exc:
        if exc.code != BizCode.SERVICE_UNAVAILABLE:
            raise
        raise InvokeFailure(code=exc.code, message=str(exc), http_status=503) from exc


def build_invoke_plan(
    invoke_call: Callable[..., Awaitable[InvokeOutcome]],
    db: AsyncSession,
    *,
    settings: ModelServiceSettings,
    tenant_id: UUID,
    request: InvokeRequestBody,
    attribution: InvokeAttribution,
    runtime: Any,
    chunk_sink: asyncio.Queue[dict[str, Any]] | None = None,
) -> InvokePlan:
    """Bind the facade call for one request (raises nothing; planning only)."""
    first_result_timeout_s, total_timeout_s = invoke_timeout_tiers(settings, request)
    diagnostics = InvokeDiagnostics(
        {
            "trace_id": attribution.request_id or get_trace_id(),
            "source_service": attribution.source_service,
            "tenant_id": str(tenant_id),
            "config_id": str(request.config_id),
            "operation": request.type,
            "stream": request.stream,
            "resource_type": attribution.resource_type,
            "resource_id": str(attribution.resource_id) if attribution.resource_id else None,
            "first_result_timeout_s": first_result_timeout_s,
            "total_timeout_s": total_timeout_s,
        }
    )
    if isinstance(request, LLMInvokeRequest) and request.stream:
        # Streamed llm: the first-frame budget covers parse + first chunk only;
        # draining runs outside the budget and inter-chunk idle is timed by the
        # facade. No result frame is emitted for this shape.
        sink = chunk_sink if chunk_sink is not None else asyncio.Queue(
            maxsize=CHUNK_QUEUE_MAXSIZE
        )
        call = partial(
            invoke_call,
            db,
            tenant_id=tenant_id,
            request=request,
            attribution=attribution,
            first_result_timeout_s=first_result_timeout_s,
            first_frame_timeout_s=None,
            idle_timeout_s=settings.invoke_llm_idle_timeout_s,
            chunk_sink=sink,
            client_pool=runtime.model_runtime.pool,
            platform=runtime.model_runtime.platform,
            cooldown_sessionmaker=runtime.database.async_session,
        )
        # 混合分组在首次查库前就开始计时，首块后仅由流式空闲档控制。
        stream_call = partial(guarded, call, timeout_s=total_timeout_s)
        return InvokePlan(
            call=DiagnosticCall(partial(_invoke, stream_call), diagnostics),
            total_timeout_s=total_timeout_s,
            chunk_sink=sink,
        )
    call = partial(
        invoke_call,
        db,
        tenant_id=tenant_id,
        request=request,
        attribution=attribution,
        first_result_timeout_s=first_result_timeout_s,
        client_pool=runtime.model_runtime.pool,
        cooldown_sessionmaker=runtime.database.async_session,
        platform=runtime.model_runtime.platform,
        media_poll_interval_s=settings.invoke_media_poll_interval_s,
        media_poll_timeout_s=settings.invoke_media_poll_timeout_s,
    )
    return InvokePlan(
        call=DiagnosticCall(partial(_invoke, call), diagnostics),
        total_timeout_s=total_timeout_s,
    )


_deadline: ContextVar[asyncio.Timeout | None] = ContextVar("invoke_deadline", default=None)


def upstream_finished() -> None:
    """上游已结束，平台用量收尾改用独立短时限，客户端取消仍然生效。"""
    deadline = _deadline.get()
    if deadline is not None and not deadline.expired():
        deadline.reschedule(None)


async def guarded(call: InvokeCall, *, timeout_s: float) -> InvokeOutcome:
    """Request-level first-frame cap, released by upstream_finished for managed streams.

    The per-candidate upstream budget lives inside the facade; this tier is
    the bail-out that keeps the host from timing out first.
    """
    try:
        async with asyncio.timeout(timeout_s) as deadline:
            token = _deadline.set(deadline)
            try:
                return await call()
            finally:
                _deadline.reset(token)
    except TimeoutError as exc:
        if isinstance(call, DiagnosticCall):
            call.diagnostics.emit(
                "model_invoke_total_timeout",
                logging.ERROR,
                error=exc,
                timeout_s=timeout_s,
            )
        raise InvokeFailure(
            code=BizCode.SERVICE_UNAVAILABLE,
            message=f"模型调用超时（>{timeout_s:g}s 未产出结果）",
            http_status=504,
        ) from exc


__all__ = [
    "CHUNK_QUEUE_MAXSIZE",
    "InvokeCall",
    "InvokePlan",
    "build_invoke_plan",
    "guarded",
    "invoke_timeout_tiers",
]
