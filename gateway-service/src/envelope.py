"""Unified failure envelope for gateway-originated responses.

Forward/gRPC failures never carry ``{"detail": ...}``: every gateway-created
error body uses the platform envelope ``{code,msg,data,error,time}``. The code
comes from the shared error-core catalog, ``msg`` is rendered in the request
language (``x-language-type`` first, then ``accept-language``), and the
operator-facing diagnostic stays in ``error``.
"""

from __future__ import annotations

import time

from error_core.codes import BizCode, http_status_for
from error_core.messages import fallback_message, user_message
from fastapi import Request


def request_locale(request: Request) -> str:
    language = (
        request.headers.get("x-language-type")
        or request.headers.get("accept-language")
        or ""
    ).lower()
    return "en" if language.startswith("en") else "zh"


def fail_envelope(request: Request, code: BizCode, detail: str) -> dict:
    """Build the platform failure envelope for a gateway-side error."""
    locale = request_locale(request)
    msg = user_message(code, locale) or fallback_message(http_status_for(code), locale)
    return {
        "code": int(code),
        "msg": msg,
        "data": {},
        "error": detail,
        "time": int(time.time() * 1000),
    }


__all__ = ["fail_envelope", "request_locale"]
