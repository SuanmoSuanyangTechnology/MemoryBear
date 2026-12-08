"""Trace context and HTTP propagation (X-Trace-Id + W3C traceparent)."""

from __future__ import annotations

import re
import uuid
from collections.abc import Mapping
from contextvars import ContextVar, Token

TRACE_ID_HEADER = "X-Trace-Id"
TRACEPARENT_HEADER = "traceparent"
_TRACE_ID_PATTERN = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")
_TRACEPARENT_PATTERN = re.compile(
    r"^([0-9a-f]{2})-([0-9a-f]{32})-([0-9a-f]{16})-([0-9a-f]{2})$"
)
_TRACEPARENT_FUTURE_SUFFIX_PATTERN = re.compile(r"^[A-Za-z0-9._:-]+$")
_MAX_TRACEPARENT_LENGTH = 256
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
    if len(candidate) < 55 or len(candidate) > _MAX_TRACEPARENT_LENGTH:
        return None
    match = _TRACEPARENT_PATTERN.fullmatch(candidate[:55])
    if match is None:
        return None
    version, trace_id, span_id, _flags = match.groups()
    if version == "ff":
        return None
    if version == "00" and len(candidate) != 55:
        return None
    if len(candidate) > 55 and (
        candidate[55] != "-"
        or _TRACEPARENT_FUTURE_SUFFIX_PATTERN.fullmatch(candidate[56:]) is None
    ):
        return None
    if trace_id == _ZERO_TRACE_ID or span_id == _ZERO_SPAN_ID:
        return None
    return trace_id


def _header_get(headers, name: str) -> str | None:
    if hasattr(headers, "get"):
        value = headers.get(name)
        if value is not None:
            return value
        lowered = name.lower()
        if lowered != name:
            value = headers.get(lowered)
            if value is not None:
                return value
    if isinstance(headers, Mapping):
        target = name.lower()
        for key, value in headers.items():
            if str(key).lower() == target:
                return value
    return None


def resolve_trace(headers) -> tuple[str, str | None]:
    """Resolve the trace id and the validated traceparent carried by a request.

    ``x-trace-id`` wins for log correlation when valid; a valid W3C
    ``traceparent`` is the fallback source (including when ``x-trace-id`` is
    absent or invalid) and is kept normalized so it can be forwarded on the
    next hop.
    """

    raw_traceparent = _header_get(headers, TRACEPARENT_HEADER)
    tp_trace_id = traceparent_trace_id(raw_traceparent)
    traceparent = raw_traceparent.strip() if tp_trace_id is not None and raw_traceparent else None

    raw_trace_id = _header_get(headers, TRACE_ID_HEADER)
    if raw_trace_id and _TRACE_ID_PATTERN.fullmatch(raw_trace_id):
        return raw_trace_id, traceparent
    if tp_trace_id is not None:
        return tp_trace_id, traceparent
    return uuid.uuid4().hex, traceparent
