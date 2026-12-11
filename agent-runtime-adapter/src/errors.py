"""Error vocabulary for the adapter domain.

Business exceptions carry a ``BizCode``; the shared FastAPI handlers map the
code to its HTTP status and localize the message from the error-core catalog.
"""

from __future__ import annotations

from typing import Any

from error_core.codes import (
    ERROR_CODE_TO_BIZ_CODE,
    HTTP_MAPPING,
    HTTP_STATUS_TO_BIZ_CODE,
    BizCode,
    as_biz_code,
    code_name,
    http_status_for,
)


class BusinessException(Exception):
    """Business rule failure rendered as the unified envelope."""

    def __init__(
        self,
        message: str,
        code: BizCode | int | None = None,
        context: dict[str, Any] | None = None,
        cause: Exception | None = None,
    ) -> None:
        self.message = message
        self.code = code if code is not None else BizCode.BAD_REQUEST
        self.context = dict(context) if context else {}
        self.cause = cause
        super().__init__(self.message)

    def __str__(self) -> str:
        member = self.code if isinstance(self.code, BizCode) else str(self.code)
        return f"{member}: {self.message}"


class I18nException(Exception):
    """Localized exception whose ``detail`` carries the envelope fields.

    The adapter currently raises none, but the shared error handlers bind a
    distinct class per handler and must not collide with ``BusinessException``.
    """

    def __init__(self, detail: dict[str, Any], status_code: int = 400) -> None:
        self.detail = detail
        self.status_code = status_code
        super().__init__(str(detail))


__all__ = [
    "BizCode",
    "BusinessException",
    "I18nException",
    "ERROR_CODE_TO_BIZ_CODE",
    "HTTP_MAPPING",
    "HTTP_STATUS_TO_BIZ_CODE",
    "as_biz_code",
    "code_name",
    "http_status_for",
]
