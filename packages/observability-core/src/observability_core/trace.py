"""Trace context and HTTP propagation (X-Trace-Id + W3C traceparent)."""

from __future__ import annotations

import re
import uuid
from contextvars import ContextVar, Token

TRACE_ID_HEADER = "X-Trace-Id"
TRACEPARENT_HEADER = "traceparent"
_TRACE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_TRACEPARENT_PATTERN = re.compile(
    r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$"
)
_ZERO_TRACE_ID = "0" * 32
_ZERO_SPAN_ID = "0" * 16
_trace_id: ContextVar[str] = ContextVar("trace_id", default="")
_traceparent: ContextVar[str] = ContextVar("traceparent", default="")


def get_trace_id() -> str:
    return _trace_id.get()


def set_trace_id(value: str) -> Token[str]:
    return _trace_id.set(value)


def reset_trace_id(token: Token[str]) -> None:
    _trace_id.reset(token)


def get_traceparent() -> str:
    return _traceparent.get()


def set_traceparent(value: str) -> Token[str]:
    return _traceparent.set(value)


def reset_traceparent(token: Token[str]) -> None:
    _traceparent.reset(token)


def normalize_trace_id(value: str | None) -> str:
    if value and _TRACE_ID_PATTERN.fullmatch(value):
        return value
    return uuid.uuid4().hex


def traceparent_trace_id(value: str | None) -> str | None:
    """Return the W3C trace-id when ``value`` is a valid ``traceparent``.

    Version ``ff`` and all-zero ids are invalid. Version ``00`` must be
    exactly 55 characters; later versions may append fields but the first
    55 characters keep the same layout.
    """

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


def resolve_trace(headers) -> tuple[str, str | None]:
    """Resolve the trace id and the validated traceparent carried by a request.

    ``x-trace-id`` wins for log correlation; a valid W3C ``traceparent`` is the
    fallback source and is kept so it can be forwarded on the next hop.
    """

    traceparent = headers.get(TRACEPARENT_HEADER)
    if traceparent_trace_id(traceparent) is None:
        traceparent = None
    trace_id = headers.get(TRACE_ID_HEADER) or traceparent_trace_id(traceparent)
    return normalize_trace_id(trace_id), traceparent
