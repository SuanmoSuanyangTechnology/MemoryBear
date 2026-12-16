import logging
import re
import uuid

from fastapi import Request
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.trace import reset_trace_id, set_trace_id

logger = logging.getLogger(__name__)

TRACE_ID_HEADER = "X-Trace-Id"
TRACEPARENT_HEADER = "traceparent"
_TRACE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_TRACEPARENT_PATTERN = re.compile(
    r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$"
)
_ZERO_TRACE_ID = "0" * 32
_ZERO_SPAN_ID = "0" * 16


def _traceparent_trace_id(value: str | None) -> str | None:
    """Return the W3C trace-id when value is a valid traceparent."""
    if not value:
        return None
    candidate = value.strip()
    if len(candidate) < 55:
        return None
    match = _TRACEPARENT_PATTERN.fullmatch(candidate[:55])
    if match is None:
        return None
    version, trace_id, span_id, _flags = match.groups()
    if version == "ff":
        return None
    if version == "00" and len(candidate) != 55:
        return None
    if len(candidate) > 55 and candidate[55] != "-":
        return None
    if trace_id == _ZERO_TRACE_ID or span_id == _ZERO_SPAN_ID:
        return None
    return trace_id


def _resolve_trace(headers) -> tuple[str, str | None]:
    traceparent = headers.get(TRACEPARENT_HEADER)
    if _traceparent_trace_id(traceparent) is None:
        traceparent = None
    trace_id = headers.get(TRACE_ID_HEADER) or _traceparent_trace_id(traceparent)
    if trace_id and _TRACE_ID_PATTERN.fullmatch(trace_id):
        return trace_id, traceparent
    return uuid.uuid4().hex, traceparent


class TraceIdMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next):
        trace_id, traceparent = _resolve_trace(request.headers)

        token = set_trace_id(trace_id)
        request.state.trace_id = trace_id
        request.state.traceparent = traceparent
        try:
            response = await call_next(request)
        finally:
            reset_trace_id(token)

        response.headers[TRACE_ID_HEADER] = trace_id
        if traceparent:
            response.headers[TRACEPARENT_HEADER] = traceparent
        return response
