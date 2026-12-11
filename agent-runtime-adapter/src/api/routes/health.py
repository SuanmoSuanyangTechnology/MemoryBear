"""Liveness and dependency readiness routes."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from observability_core.request_logging import log_request_failure

from ...runtime import ProcessRuntime
from ..schemas.health import ComponentHealth, HealthResponse

router = APIRouter(prefix="/health", tags=["Health"])


def _timestamp_ms() -> int:
    return time.time_ns() // 1_000_000


async def _probe_component(
    probe: Callable[[], Awaitable[bool]],
    timeout_seconds: float,
) -> ComponentHealth:
    started = time.perf_counter_ns()
    try:
        async with asyncio.timeout(timeout_seconds):
            available = await probe()
        status = "up" if available else "down"
        error_type = None if available else "Unavailable"
    except TimeoutError:
        status = "timeout"
        error_type = "TimeoutError"
    except Exception as exc:  # noqa: BLE001 - a failed probe reports, never raises
        status = "down"
        error_type = type(exc).__name__
    latency_ms = max(0, (time.perf_counter_ns() - started) // 1_000_000)
    return ComponentHealth(status=status, latency_ms=latency_ms, error_type=error_type)


@router.get("/live", response_model=HealthResponse)
async def live(request: Request) -> HealthResponse:
    return HealthResponse(
        status="alive",
        checked_at_ms=_timestamp_ms(),
        trace_id=request.state.trace_id,
    )


@router.get("/ready", response_model=HealthResponse)
async def ready(request: Request) -> HealthResponse | JSONResponse:
    runtime: ProcessRuntime = request.app.state.runtime
    timeout_seconds = runtime.settings.agent_runtime_health_probe_timeout_seconds
    names = ("database", "control_plane")
    probes = (runtime.database.ping, runtime.engine.health)
    results = await asyncio.gather(
        *(_probe_component(probe, timeout_seconds) for probe in probes)
    )
    components = dict(zip(names, results, strict=True))
    is_ready = all(component.status == "up" for component in results)
    response = HealthResponse(
        status="ready" if is_ready else "not_ready",
        checked_at_ms=_timestamp_ms(),
        trace_id=request.state.trace_id,
        code=None if is_ready else "AGENT_RUNTIME_NOT_READY",
        retryable=None if is_ready else True,
        components=components,
    )
    if is_ready:
        return response
    log_request_failure(
        request,
        status_code=503,
        response_code=None,
        error_code="AGENT_RUNTIME_NOT_READY",
        message="Agent runtime adapter dependencies are not ready",
        params={
            "components": {
                name: component.model_dump(exclude_none=True)
                for name, component in components.items()
            }
        },
        retryable=True,
    )
    return JSONResponse(
        status_code=503,
        content=response.model_dump(mode="json", exclude_none=True),
    )
