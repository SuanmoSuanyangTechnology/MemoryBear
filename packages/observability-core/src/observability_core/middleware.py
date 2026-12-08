"""ASGI trace middleware that adopts or generates a trace id per request."""

from __future__ import annotations

from starlette.datastructures import Headers, MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from .trace import (
    TRACE_ID_HEADER,
    TRACEPARENT_HEADER,
    reset_trace_id,
    reset_traceparent,
    resolve_trace,
    set_trace_id,
    set_traceparent,
)


class TraceIdMiddleware:
    """Validate or generate a trace ID for every HTTP request without buffering."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        trace_id, traceparent = resolve_trace(Headers(scope=scope))
        token = set_trace_id(trace_id)
        traceparent_token = set_traceparent(traceparent or "")
        state = scope.get("state")
        if not isinstance(state, dict):
            state = {}
            scope["state"] = state
        state["trace_id"] = trace_id
        state["traceparent"] = traceparent

        async def send_with_trace(message: Message) -> None:
            if message["type"] == "http.response.start":
                outgoing = {**message, "headers": list(message.get("headers", ()))}
                headers = MutableHeaders(scope=outgoing)
                headers[TRACE_ID_HEADER] = trace_id
                if traceparent:
                    headers[TRACEPARENT_HEADER] = traceparent
                await send(outgoing)
                return
            await send(message)

        try:
            await self.app(scope, receive, send_with_trace)
        finally:
            reset_traceparent(traceparent_token)
            reset_trace_id(token)
