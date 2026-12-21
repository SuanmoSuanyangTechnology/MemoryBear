from __future__ import annotations

import asyncio
from types import SimpleNamespace
from typing import Any

import pytest

fastapi = pytest.importorskip("fastapi")
httpx = pytest.importorskip("httpx")
pydantic = pytest.importorskip("pydantic")
starlette_exceptions = pytest.importorskip("starlette.exceptions")

from error_core.codes import BizCode  # noqa: E402
from error_core.fastapi_handlers import (  # noqa: E402
    ErrorHandlerDeps,
    auth_rejection_content,
    register_error_handlers,
    request_locale,
    request_validation_detail,
    validation_error_content,
)
from error_core.middleware import LanguageContextMiddleware  # noqa: E402
from error_core.translations import get_current_locale, locale_context  # noqa: E402


class _BusinessError(Exception):
    def __init__(
        self,
        message: str,
        *,
        code: BizCode | int | str = BizCode.BAD_REQUEST,
        context: dict[str, Any] | None = None,
        data: Any = None,
    ) -> None:
        super().__init__(message)
        self.message = message
        self.code = code
        self.context = context or {}
        self.data = data


class _I18nError(starlette_exceptions.HTTPException):
    def __init__(
        self,
        status_code: int,
        detail: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(status_code=status_code, detail=detail, headers=headers)


_TRANSLATIONS = {
    "zh": {
        "errors.common.unauthorized": "未授权访问",
        "errors.common.forbidden": "禁止访问",
        "errors.common.not_found": "资源不存在",
        "errors.common.method_not_allowed": "请求方法不允许",
        "errors.common.validation_failed": "参数校验失败",
        "errors.common.internal_error": "服务内部错误",
        "errors.validation.missing_field": "缺少字段 {field}",
        "errors.validation.invalid_field": "字段无效 {field}",
    },
    "en": {
        "errors.common.unauthorized": "Unauthorized",
        "errors.common.forbidden": "Forbidden",
        "errors.common.not_found": "Not Found",
        "errors.common.method_not_allowed": "Method Not Allowed",
        "errors.common.validation_failed": "Validation failed",
        "errors.common.internal_error": "Internal Server Error",
        "errors.validation.missing_field": "Missing field {field}",
        "errors.validation.invalid_field": "Invalid field {field}",
    },
}


def _translate(key: str, locale: str = "zh", **params: object) -> str:
    table = _TRANSLATIONS.get(locale, _TRANSLATIONS["zh"])
    template = table.get(key, key)
    return template.format(**params) if params else template


def _filter_string(text: str) -> str:
    return text.replace("secret@example.com", "[EMAIL]")


def _filter_message(message: str, context: dict[str, Any] | None) -> tuple[str, dict[str, Any]]:
    cleaned_ctx = {
        k: _filter_string(v) if isinstance(v, str) else v for k, v in (context or {}).items()
    }
    return _filter_string(message), cleaned_ctx


def _make_deps(
    logged: list[dict[str, Any]],
    *,
    unhandled_code: BizCode | None = None,
    trace_id: str = "trace-default",
) -> ErrorHandlerDeps:
    def log_failure(request, **kwargs: Any) -> None:
        logged.append({"path": request.url.path, **kwargs})

    return ErrorHandlerDeps(
        business_exception=_BusinessError,
        i18n_exception=_I18nError,
        translate=_translate,
        get_default_locale=lambda: "zh",
        log_failure=log_failure,
        filter_message=_filter_message,
        filter_string=_filter_string,
        get_trace_id=lambda: trace_id,
        unhandled_exception_code=unhandled_code,
    )


def test_request_validation_detail_scrubs_inputs_and_uuids() -> None:
    detail = request_validation_detail(
        [
            {"type": "missing", "loc": ("body", "name"), "msg": "Field required"},
            {
                "type": "uuid_parsing",
                "loc": ("body", "user_id"),
                "msg": "invalid uuid bad-uuid-123",
                "input": "bad-uuid-123",
            },
            {
                "type": "value_error",
                "loc": ("body", "secret"),
                "msg": "Value error, rejected supersecret",
                "input": "supersecret",
            },
        ]
    )
    assert "name: 必填字段" in detail
    assert "user_id: 必须是合法的 UUID" in detail
    assert "bad-uuid-123" not in detail
    assert "supersecret" not in detail
    assert "secret: rejected [已隐藏]" in detail
    assert request_validation_detail([]) == "请求参数校验失败"


def test_auth_rejection_and_validation_error_content() -> None:
    content_401 = auth_rejection_content(401, "token=abc", "en", translate=_translate)
    assert content_401["code"] == BizCode.UNAUTHORIZED.value
    assert content_401["msg"] == "Unauthorized"
    assert "abc" not in content_401["error"]

    content_403 = auth_rejection_content(403, "denied", "zh", translate=_translate)
    assert content_403["code"] == BizCode.FORBIDDEN.value
    assert content_403["msg"] == "禁止访问"

    class Payload(pydantic.BaseModel):
        count: int

    with pytest.raises(pydantic.ValidationError) as exc_info:
        Payload(count="not-an-int")  # type: ignore[arg-type]

    payload = validation_error_content(
        exc_info.value, "en", translate=_translate, trace_id="tr-val"
    )
    assert payload["success"] is False
    assert payload["code"] == BizCode.VALIDATION_FAILED.value
    assert payload["error_code"] == "VALIDATION_FAILED"
    assert payload["msg"] == "Validation failed"
    assert payload["errors"][0]["field"] == "count"
    assert "trace_id=tr-val" in payload["error"]


def test_request_locale_falls_back_to_context_then_default() -> None:
    deps = _make_deps([])
    req = SimpleNamespace(state=SimpleNamespace())
    assert request_locale(req, deps) == "zh"  # type: ignore[arg-type]
    with locale_context("en"):
        assert request_locale(req, deps) == "en"  # type: ignore[arg-type]
        req_with_state = SimpleNamespace(state=SimpleNamespace(language="zh"))
        assert request_locale(req_with_state, deps) == "zh"  # type: ignore[arg-type]


def test_register_error_handlers_end_to_end() -> None:
    async def scenario() -> None:
        logged: list[dict[str, Any]] = []
        deps = _make_deps(logged, trace_id="trace-xyz")
        app = fastapi.FastAPI()
        app.add_middleware(LanguageContextMiddleware)
        register_error_handlers(app, deps)

        class Item(pydantic.BaseModel):
            count: int

        @app.get("/business")
        async def business_route():
            raise _BusinessError(
                "failed for secret@example.com",
                code=BizCode.SERVICE_UNAVAILABLE,
                data={"owner": "secret@example.com"},
            )

        @app.get("/i18n")
        async def i18n_route():
            raise _I18nError(
                status_code=429,
                detail={
                    "code": BizCode.RATE_LIMIT_EXCEEDED.value,
                    "msg": "limit hit for secret@example.com",
                },
                headers={"Retry-After": "45"},
            )

        @app.post("/validate")
        async def validate_route(item: Item):
            return {"count": item.count}

        @app.get("/pydantic")
        async def pydantic_route():
            Item(count="bad")  # type: ignore[arg-type]

        @app.get("/http-auth")
        async def http_auth_route():
            raise starlette_exceptions.HTTPException(
                status_code=401,
                detail="rejected secret@example.com token=abc",
                headers={"WWW-Authenticate": "Bearer"},
            )

        @app.get("/http-teapot")
        async def http_teapot_route():
            raise starlette_exceptions.HTTPException(status_code=418, detail="teapot")

        @app.get("/boom")
        async def boom_route():
            raise RuntimeError("db error for secret@example.com")

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # 1. BusinessException with masked data diagnostic and retryable=True.
            r = await client.get("/business", headers={"Accept-Language": "en-US"})
            assert r.status_code == 503
            assert r.headers["x-trace-id"] == "trace-xyz"
            assert r.headers["content-language"] == "en"
            body = r.json()
            assert body["code"] == BizCode.SERVICE_UNAVAILABLE.value
            assert "secret@example.com" not in body["error"]
            assert "[EMAIL]" in body["error"]
            assert logged[-1]["retryable"] is True

            # 2. I18nException forwards custom headers and legacy fields.
            r = await client.get("/i18n", headers={"X-Language-Type": "en"})
            assert r.status_code == 429
            assert r.headers["retry-after"] == "45"
            assert r.headers["content-language"] == "en"
            body = r.json()
            assert body["code"] == BizCode.RATE_LIMIT_EXCEEDED.value
            assert body["message"] == body["msg"]
            assert "secret@example.com" not in body["msg"]

            # 3. RequestValidationError returns 422 envelope.
            r = await client.post("/validate", json={}, headers={"X-Language-Type": "en"})
            assert r.status_code == 422
            assert r.headers["content-language"] == "en"
            assert r.json()["code"] == BizCode.VALIDATION_FAILED.value
            assert r.json()["msg"] == "Validation failed"

            # 4. Direct PydanticValidationError returns legacy 422 envelope.
            r = await client.get("/pydantic", headers={"X-Language-Type": "en"})
            assert r.status_code == 422
            body = r.json()
            assert body["success"] is False
            assert body["errors"][0]["field"] == "count"

            # 5. HTTPException forwards WWW-Authenticate and masks detail.
            r = await client.get("/http-auth", headers={"X-Language-Type": "en"})
            assert r.status_code == 401
            assert r.headers["www-authenticate"] == "Bearer"
            assert r.headers["content-language"] == "en"
            body = r.json()
            assert body["code"] == BizCode.UNAUTHORIZED.value
            assert body["msg"] == "Unauthorized"
            assert "secret@example.com" not in body["error"]
            assert "abc" not in body["error"]

            # 6. 405 Method Not Allowed from router preserves Allow header.
            r = await client.get("/validate", headers={"X-Language-Type": "en"})
            assert r.status_code == 405
            assert "POST" in r.headers.get("allow", "")
            assert r.json()["msg"] == "Method Not Allowed"

            # 7. Unmapped HTTP status uses fallback_message and BAD_REQUEST code.
            r = await client.get("/http-teapot", headers={"X-Language-Type": "en"})
            assert r.status_code == 418
            assert r.json()["code"] == BizCode.BAD_REQUEST.value
            assert "Request failed" in r.json()["msg"]

            # 8. Unhandled Exception (dev mode): masks detail, stamps trace & Content-Language.
            r = await client.get("/boom", headers={"X-Language-Type": "en"})
            assert r.status_code == 500
            assert r.headers["x-trace-id"] == "trace-xyz"
            assert r.headers["content-language"] == "en"
            body = r.json()
            assert body["code"] == BizCode.INTERNAL_ERROR.value
            assert body["msg"] == "Internal Server Error"
            assert "secret@example.com" not in body["error"]
            assert "[EMAIL]" in body["error"]
            assert get_current_locale() is None

            # 9. Production mode exposes only exception class name.
            app.state.runtime = SimpleNamespace(
                settings=SimpleNamespace(environment="production")
            )
            r = await client.get("/boom", headers={"X-Language-Type": "en"})
            assert r.status_code == 500
            body = r.json()
            assert "RuntimeError" in body["error"]
            assert "db error" not in body["error"]
            assert get_current_locale() is None

    asyncio.run(scenario())


def test_unhandled_exception_code_override() -> None:
    async def scenario() -> None:
        logged: list[dict[str, Any]] = []
        deps = _make_deps(
            logged,
            unhandled_code=BizCode.EXTERNAL_CATALOG_UNAVAILABLE,
            trace_id="trace-market",
        )
        app = fastapi.FastAPI()
        app.add_middleware(LanguageContextMiddleware)
        register_error_handlers(app, deps)

        @app.get("/boom")
        async def boom():
            raise RuntimeError("upstream down")

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r = await client.get("/boom", headers={"X-Language-Type": "en"})
            assert r.status_code == 503
            assert r.headers["x-trace-id"] == "trace-market"
            assert r.headers["content-language"] == "en"
            assert r.json()["code"] == BizCode.EXTERNAL_CATALOG_UNAVAILABLE.value

    asyncio.run(scenario())


def test_request_locale_rejects_invalid_and_non_ascii_state_language() -> None:
    deps = _make_deps([])
    req_non_ascii = SimpleNamespace(state=SimpleNamespace(language="日本語"))
    req_unsupported = SimpleNamespace(state=SimpleNamespace(language="fr-FR"))
    req_regional = SimpleNamespace(state=SimpleNamespace(language="en-US"))

    assert request_locale(req_non_ascii, deps) == "zh"  # type: ignore[arg-type]
    assert request_locale(req_unsupported, deps) == "zh"  # type: ignore[arg-type]
    assert request_locale(req_regional, deps) == "en"  # type: ignore[arg-type]
    with locale_context("en"):
        assert request_locale(req_non_ascii, deps) == "en"  # type: ignore[arg-type]

    async def scenario() -> None:
        logged: list[dict[str, Any]] = []
        app = fastapi.FastAPI()
        register_error_handlers(app, _make_deps(logged))

        @app.get("/bad-state")
        async def bad_state(request: fastapi.Request):
            request.state.language = "日本語"
            raise _BusinessError("boom", code=BizCode.BAD_REQUEST)

        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            r = await client.get("/bad-state")
            assert r.status_code == 400
            assert r.headers["content-language"] == "zh"

    asyncio.run(scenario())
