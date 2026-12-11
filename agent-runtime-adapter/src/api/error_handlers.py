"""Bind the shared error handlers to this service's exception and i18n types."""

from __future__ import annotations

from typing import Any

from error_core.fastapi_handlers import ErrorHandlerDeps
from error_core.fastapi_handlers import register_error_handlers as _register_error_handlers
from fastapi import FastAPI
from observability_core.request_logging import log_request_failure
from observability_core.trace import TRACE_ID_HEADER, get_trace_id

from ..errors import BusinessException, I18nException
from ..i18n import get_default_locale, translate


def _pass_message(
    message: str, context: dict[str, Any] | None
) -> tuple[str, dict[str, Any]]:
    return message, dict(context) if context else {}


def _pass_string(value: str) -> str:
    return value


_deps = ErrorHandlerDeps(
    business_exception=BusinessException,
    i18n_exception=I18nException,
    translate=translate,
    get_default_locale=get_default_locale,
    log_failure=log_request_failure,
    filter_message=_pass_message,
    filter_string=_pass_string,
    get_trace_id=get_trace_id,
    trace_header=TRACE_ID_HEADER,
)


def register_error_handlers(application: FastAPI) -> None:
    _register_error_handlers(application, _deps)


__all__ = ["register_error_handlers"]
