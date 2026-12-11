"""Minimal zh/en catalog for envelope-level messages.

Domain error texts come from the shared ``error_core`` catalogs (keyed by
``BizCode`` member name); this catalog only covers the generic keys the shared
FastAPI error handlers render.
"""

from __future__ import annotations

from typing import Any

_CATALOG: dict[str, dict[str, str]] = {
    "zh": {
        "errors.common.unauthorized": "未认证或身份信息缺失",
        "errors.common.bad_request": "请求参数错误",
        "errors.common.forbidden": "无权访问",
        "errors.common.not_found": "资源不存在",
        "errors.common.conflict": "请求冲突",
        "errors.common.validation_failed": "请求参数校验失败",
        "errors.common.internal_error": "服务内部错误",
        "errors.common.service_unavailable": "服务暂时不可用，请稍后重试",
        "errors.common.payload_too_large": "请求体过大",
        "errors.common.too_many_requests": "请求过于频繁，请稍后重试",
        "errors.runtime.invalid_attachment": "附件不合法：{detail}",
    },
    "en": {
        "errors.common.unauthorized": "Unauthenticated or missing identity",
        "errors.common.bad_request": "Invalid request parameters",
        "errors.common.forbidden": "Access denied",
        "errors.common.not_found": "Resource not found",
        "errors.common.conflict": "Request conflict",
        "errors.common.validation_failed": "Request validation failed",
        "errors.common.internal_error": "Internal server error",
        "errors.common.service_unavailable": (
            "Service is temporarily unavailable, please try again later"
        ),
        "errors.common.payload_too_large": "Request payload is too large",
        "errors.common.too_many_requests": "Too many requests, please try again later",
        "errors.runtime.invalid_attachment": "Invalid attachment: {detail}",
    },
}

_default_locale = "zh"


def configure(locale: str) -> None:
    global _default_locale
    if locale in _CATALOG:
        _default_locale = locale


def get_default_locale() -> str:
    return _default_locale


def translate(key: str, locale: str | None = None, **params: Any) -> str:
    selected = locale if locale in _CATALOG else _default_locale
    template = _CATALOG[selected].get(key) or _CATALOG[_default_locale].get(key) or key
    if params:
        try:
            return template.format(**params)
        except (KeyError, IndexError, ValueError, TypeError):
            return template
    return template
