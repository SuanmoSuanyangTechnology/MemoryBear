"""Legacy-compatible error serialization for the migrated management API.

The handler logic lives in ``error_core.fastapi_handlers``; this module binds
it to the application service's exception types, translator, logging sink,
masking helpers, and trace implementation.
"""

from __future__ import annotations

import logging
from typing import Any

from error_core.codes import BizCode, http_status_for, is_known_code
from error_core.diagnostics import format_diagnostics
from error_core.envelope import fail
from error_core.fastapi_handlers import (
    ErrorHandlerDeps,
)
from error_core.fastapi_handlers import (
    auth_rejection_content as _auth_rejection_content,
)
from error_core.fastapi_handlers import (
    register_error_handlers as _register_error_handlers,
)
from error_core.fastapi_handlers import (
    render_error as _render_error,
)
from error_core.fastapi_handlers import (
    validation_error_content as _validation_error_content,
)
from error_core.knowledge import knowledge_message
from error_core.messages import user_message
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response
from observability_core.trace import TRACE_ID_HEADER, get_trace_id
from pydantic import ValidationError as PydanticValidationError

from ..errors import BusinessException, ChatDatabaseBusy, I18nException
from ..i18n import get_default_locale, translate
from ..integrations.knowledge.errors import KnowledgeClientError, KnowledgeServiceError
from ..integrations.model.errors import ModelInvokeCancelledError
from ..request_logging import log_request_failure
from ..sensitive import SensitiveDataFilter

logger = logging.getLogger(__name__)

_deps = ErrorHandlerDeps(
    business_exception=BusinessException,
    i18n_exception=I18nException,
    translate=translate,
    get_default_locale=get_default_locale,
    log_failure=log_request_failure,
    filter_message=SensitiveDataFilter.filter_message,
    filter_string=SensitiveDataFilter.filter_string,
    get_trace_id=get_trace_id,
    trace_header=TRACE_ID_HEADER,
)


def auth_rejection_content(http_status: int, detail: str, language: str) -> dict[str, Any]:
    """The envelope HTTP and gRPC render for an authentication rejection."""

    return _auth_rejection_content(
        http_status,
        SensitiveDataFilter.filter_string(detail),
        language,
        translate=translate,
    )


def validation_error_content(
    exc: PydanticValidationError,
    language: str,
    *,
    trace_id: str | None = None,
) -> dict[str, Any]:
    """Pydantic errors -> the legacy 422 envelope (HTTP handler and gRPC share it)."""

    return _validation_error_content(exc, language, translate=translate, trace_id=trace_id)


def render_error(
    request: Request,
    *,
    status_code: int,
    content: dict,
    error_code: str,
    message: str,
    params: dict | None = None,
    retryable: bool | None = None,
    exception: BaseException | None = None,
    validation_errors: list[dict] | None = None,
) -> JSONResponse:
    """Log every failure, then render the legacy envelope unchanged."""

    return _render_error(
        request,
        _deps,
        status_code=status_code,
        content=content,
        error_code=error_code,
        message=message,
        params=params,
        retryable=retryable,
        exception=exception,
        validation_errors=validation_errors,
    )


def register_error_handlers(application: FastAPI) -> None:
    _register_error_handlers(application, _deps)
    original_unhandled_handler = application.exception_handlers[Exception]

    @application.exception_handler(ChatDatabaseBusy)
    async def chat_database_busy_handler(request: Request, exc: ChatDatabaseBusy):
        code = BizCode.SERVICE_UNAVAILABLE
        language = getattr(request.state, "language", None) or get_default_locale()
        message = user_message(code, language) or exc.message
        response = render_error(
            request,
            status_code=http_status_for(code),
            content=fail(
                code,
                message,
                format_diagnostics(trace_id=get_trace_id(), detail=exc.message),
            ),
            error_code=code.name,
            message=message,
            retryable=True,
        )
        response.headers["Retry-After"] = exc.retry_after
        response.headers.add_vary_header("X-Language-Type, Accept-Language")
        return response

    @application.exception_handler(Exception)
    async def knowledge_error_handler(request: Request, exc: Exception):
        if not isinstance(exc, KnowledgeClientError) or (
            isinstance(exc, KnowledgeServiceError) and exc.status_code < 400
        ):
            return await original_unhandled_handler(request, exc)
        if isinstance(exc, KnowledgeServiceError):
            status, code, detail = 500, exc.code, exc.diagnostic
            headers = {
                key: value
                for key, value in exc.headers.items()
                if key.lower() not in {"content-length", "content-type"}
            }
            trace_id = exc.trace_id
        else:
            from ..integrations.knowledge.errors import (
                KnowledgeProtocolError,
                KnowledgeTimeoutError,
            )

            status = 500
            code = (
                BizCode.KB_UPSTREAM_RESPONSE_INVALID if isinstance(exc, KnowledgeProtocolError)
                else BizCode.KB_REQUEST_TIMEOUT if isinstance(exc, KnowledgeTimeoutError)
                else BizCode.KB_HTTP_SERVICE_UNAVAILABLE
            )
            detail = type(exc).__name__
            headers = {}
            trace_id = getattr(request.state, "trace_id", None) or get_trace_id()
        locale = getattr(request.state, "language", None) or get_default_locale()
        message = knowledge_message(code, locale, legacy_message=getattr(exc, "user_message", None))
        response = render_error(
            request,
            status_code=status,
            content=fail(code, message, SensitiveDataFilter.filter_string(detail)),
            error_code=str(code),
            message=message,
            exception=exc,
        )
        response.headers.update(headers)
        if is_known_code(code):
            response.headers["Content-Language"] = locale
        if trace_id:
            response.headers[TRACE_ID_HEADER] = trace_id
        return response

    @application.exception_handler(ModelInvokeCancelledError)
    async def invoke_cancelled_handler(
        request: Request, exc: ModelInvokeCancelledError
    ) -> Response:
        # 499 client-disconnect semantics (design §7.3 / E-02): log only, an
        # empty status, no error envelope.
        trace_id = getattr(request.state, "trace_id", None) or get_trace_id()
        logger.info("model_invoke_cancelled trace_id=%s", trace_id)
        response = Response(status_code=499)
        response.headers[TRACE_ID_HEADER] = trace_id
        return response


__all__ = [
    "auth_rejection_content",
    "register_error_handlers",
    "render_error",
    "validation_error_content",
]
