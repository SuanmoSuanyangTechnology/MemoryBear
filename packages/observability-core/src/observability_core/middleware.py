"""ASGI trace middleware that adopts or generates a trace id per request."""

from __future__ import annotations

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from .trace import (
    TRACE_ID_HEADER,
    TRACEPARENT_HEADER,
    reset_trace_id,
    reset_traceparent,
    resolve_trace,
    set_trace_id,
    set_traceparent,
)


class TraceIdMiddleware(BaseHTTPMiddleware):
    """Validate or generate a trace ID for every request."""

    async def dispatch(self, request: Request, call_next) -> Response:
        trace_id, traceparent = resolve_trace(request.headers)
        token = set_trace_id(trace_id)
        traceparent_token = set_traceparent(traceparent) if traceparent else None
        request.state.trace_id = trace_id
        request.state.traceparent = traceparent
        try:
            response = await call_next(request)
        finally:
            if traceparent_token is not None:
                reset_traceparent(traceparent_token)
            reset_trace_id(token)
        response.headers[TRACE_ID_HEADER] = trace_id
        if traceparent:
            response.headers[TRACEPARENT_HEADER] = traceparent
        return response
