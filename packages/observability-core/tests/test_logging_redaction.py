from __future__ import annotations

import io
import json
import logging
from types import MappingProxyType

from starlette.datastructures import Headers

from observability_core.logging import (
    JsonFormatter,
    SensitiveDataFilter,
    TextFormatter,
    TraceIdFilter,
    log_diagnostic,
    setup_logging,
)
from observability_core.redaction import redact_argument, redact_for_log
from observability_core.trace import reset_trace_id, set_trace_id


class _SensitiveObject:
    def __init__(self, text: str) -> None:
        self._text = text

    def __str__(self) -> str:
        return self._text


def _make_record(
    msg: str,
    *args: object,
    level: int = logging.INFO,
    exc_info=None,
    stack_info: str | None = None,
    extra: dict | None = None,
) -> logging.LogRecord:
    record = logging.LogRecord(
        name="test.logger",
        level=level,
        pathname=__file__,
        lineno=1,
        msg=msg,
        args=args,
        exc_info=exc_info,
        sinfo=stack_info,
    )
    if extra:
        for key, value in extra.items():
            setattr(record, key, value)
    return record


def test_json_formatter_redacts_exception_and_stack_info() -> None:
    formatter = JsonFormatter(service_name="model-service", instance="pod-1")
    try:
        raise RuntimeError(
            "connect failed postgresql://admin:supersecret@db:5432/app "
            "Authorization: Bearer eyJ.secret.jwt api_key=sk-live-12345"
        )
    except RuntimeError as exc:
        record = _make_record(
            "upstream failure",
            level=logging.ERROR,
            exc_info=(type(exc), exc, exc.__traceback__),
            stack_info="Stack frame: https://user:stackpass@internal/v1?X-Amz-Signature=sig999",
        )

    payload = json.loads(formatter.format(record))
    assert "supersecret" not in payload["exception"]
    assert "eyJ.secret.jwt" not in payload["exception"]
    assert "sk-live-12345" not in payload["exception"]
    assert "postgresql://***@db:5432/app" in payload["exception"]
    assert "Authorization: ***" in payload["exception"]
    assert "api_key=***" in payload["exception"]

    assert "stack_info" in payload
    assert "stackpass" not in payload["stack_info"]
    assert "sig999" not in payload["stack_info"]
    assert "X-Amz-Signature=***" in payload["stack_info"]


def test_json_formatter_redacts_cached_exc_text() -> None:
    formatter = JsonFormatter(service_name="gateway-service")
    record = _make_record("cached error", level=logging.ERROR)
    record.exc_text = "ValueError: redis://:redispass@cache:6379/0"

    payload = json.loads(formatter.format(record))
    assert "redispass" not in payload["exception"]
    assert "redis://***@cache:6379/0" in payload["exception"]


def test_json_formatter_redacts_credential_extras_and_preserves_json_types() -> None:
    formatter = JsonFormatter(service_name="gateway-service")
    record = _make_record(
        "request auth",
        extra={
            "api_key": "sk-live-secret",
            "password": 123456,
            "authorization": "raw-token-value",
            "set_cookie": "sid=secret-session",
            "user_id": None,
            "status_code": 200,
            "cached": False,
            "headers": {
                "Authorization": "Bearer jwt-value",
                "X-Api-Key": "sk-nested-999",
                "Accept": "application/json",
            },
            "urls": ["https://u:p@example.com/path?token=tok123"],
            "api_key_id": "ak-public-id-42",
        },
    )

    payload = json.loads(formatter.format(record))
    assert payload["api_key"] == "***"
    assert payload["password"] == "***"
    assert payload["authorization"] == "***"
    assert payload["set_cookie"] == "***"
    assert payload["user_id"] is None
    assert payload["status_code"] == 200
    assert payload["cached"] is False
    assert payload["api_key_id"] == "ak-public-id-42"
    assert payload["headers"] == {
        "Authorization": "***",
        "X-Api-Key": "***",
        "Accept": "application/json",
    }
    assert payload["urls"] == ["https://***@example.com/path?token=***"]


def test_json_formatter_does_not_overwrite_reserved_envelope_fields() -> None:
    formatter = JsonFormatter(service_name="gateway-service")
    record = _make_record(
        "hello",
        extra={"service": "spoofed-service", "level": "CRITICAL", "custom_tag": "ok"},
    )

    payload = json.loads(formatter.format(record))
    assert payload["service"] == "gateway-service"
    assert payload["level"] == "INFO"
    assert payload["custom_tag"] == "ok"


def test_text_formatter_redacts_credential_extras_and_nested_mappings() -> None:
    formatter = TextFormatter()
    record = _make_record(
        "auth event",
        extra={
            "trace_id": "trace-1",
            "api_key": "sk-text-secret",
            "authorization": "raw-auth-value",
            "cookie": "session=abc",
            "headers": {"X-Api-Key": "sk-nested", "Accept": "text/plain"},
            "api_key_id": "ak-visible-1",
        },
    )

    rendered = formatter.format(record)
    assert "sk-text-secret" not in rendered
    assert "raw-auth-value" not in rendered
    assert "session=abc" not in rendered
    assert "sk-nested" not in rendered
    assert "api_key=***" in rendered
    assert "authorization=***" in rendered
    assert "cookie=***" in rendered
    assert "api_key_id=ak-visible-1" in rendered


def test_redact_argument_handles_all_credential_fields_and_generic_mappings() -> None:
    headers = Headers(
        {"Authorization": "Bearer secret-jwt", "Set-Cookie": "sid=xyz", "Accept": "*"}
    )
    nested = MappingProxyType(
        {
            "passwd": "p1",
            "signature": "sig1",
            "credential": "cred1",
            "clientAuth": "auth1",
            "safe": "ok",
        }
    )

    redacted_headers = redact_argument(headers)
    assert redacted_headers["authorization"] == "***"
    assert redacted_headers["set-cookie"] == "***"
    assert redacted_headers["accept"] == "*"

    redacted_nested = redact_argument(nested)
    assert redacted_nested == {
        "passwd": "***",
        "signature": "***",
        "credential": "***",
        "clientAuth": "***",
        "safe": "ok",
    }


def test_redact_for_log_masks_cookie_and_passwd_query_params() -> None:
    url = "https://example.com/cb?session_cookie=abc123&user_passwd=pw1&page=2"
    masked = redact_for_log(url)
    assert "abc123" not in masked
    assert "pw1" not in masked
    assert "page=2" in masked


def test_log_diagnostic_scrubs_empty_overlapping_secrets_and_custom_objects() -> None:
    stream = io.StringIO()
    logger_name = "test.diagnostic.isolated"
    diag_logger = logging.getLogger(logger_name)
    diag_logger.handlers.clear()
    diag_logger.propagate = False
    diag_logger.setLevel(logging.INFO)
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter(service_name="model-service"))
    handler.addFilter(SensitiveDataFilter())
    handler.addFilter(TraceIdFilter())
    diag_logger.addHandler(handler)

    token = set_trace_id("active-trace-99")
    try:
        log_diagnostic(
            diag_logger,
            logging.WARNING,
            {
                "event": "provider_failed",
                "detail": "key sk-abc-extended failed",
                "upstream_url": _SensitiveObject(
                    "https://user:objpass@api.example.com/v1?secret=sk-abc-extended"
                ),
                "nested": {"authorization": "raw-header", "attempt": 1},
            },
            secrets=("", "sk-abc", "sk-abc-extended"),
        )
    finally:
        reset_trace_id(token)
        diag_logger.removeHandler(handler)
        handler.close()

    envelope = json.loads(stream.getvalue().strip())
    assert envelope["trace_id"] == "active-trace-99"
    body = json.loads(envelope["message"])
    assert body["event"] == "provider_failed"
    assert body["detail"] == "key *** failed"
    assert "extended" not in body["detail"]
    assert "objpass" not in body["upstream_url"]
    assert "sk-abc" not in body["upstream_url"]
    assert body["nested"] == {"authorization": "***", "attempt": 1}


def test_setup_logging_json_mode_end_to_end_redacts_exception_and_extras() -> None:
    root = logging.getLogger()
    saved_handlers = list(root.handlers)
    saved_level = root.level
    stream = io.StringIO()
    try:
        setup_logging(
            service_name="gateway-service",
            level=" info ",
            log_format="json",
            stream=stream,
            capture_uvicorn=False,
        )
        token = set_trace_id("trace-e2e-1")
        try:
            try:
                raise ConnectionError("redis://:topsecret@10.0.0.1:6379/0")
            except ConnectionError:
                logging.getLogger("test.e2e").exception(
                    "connect failed",
                    extra={"api_key": "sk-e2e-secret", "retry": 1},
                )
        finally:
            reset_trace_id(token)
    finally:
        for handler in list(root.handlers):
            if handler not in saved_handlers:
                root.removeHandler(handler)
                handler.close()
        root.setLevel(saved_level)

    entry = json.loads(stream.getvalue().strip())
    assert entry["trace_id"] == "trace-e2e-1"
    assert entry["api_key"] == "***"
    assert entry["retry"] == 1
    assert "topsecret" not in entry["exception"]
    assert "redis://***@10.0.0.1:6379/0" in entry["exception"]


def test_sensitive_data_filter_redacts_mapping_interpolation_and_circular_refs() -> None:
    filt = SensitiveDataFilter()
    record = _make_record(
        "user=%(user)s auth=%(authorization)s",
        {"user": "alice", "authorization": "raw-jwt-value"},
    )
    assert filt.filter(record) is True
    assert record.getMessage() == "user=alice auth=***"

    circular: dict[str, object] = {"password": "pw"}
    circular["self"] = circular
    redacted = redact_argument(circular)
    assert redacted == {"password": "***", "self": "<circular>"}


def test_caller_structured_diagnostic_extra_cannot_bypass_redaction() -> None:
    for fmt_name, formatter in (
        ("json", JsonFormatter(service_name="gateway-service")),
        ("text", TextFormatter()),
    ):
        stream = io.StringIO()
        logger = logging.getLogger(f"test.spoof.{fmt_name}")
        logger.handlers.clear()
        logger.propagate = False
        logger.setLevel(logging.INFO)
        handler = logging.StreamHandler(stream)
        handler.setFormatter(formatter)
        handler.addFilter(SensitiveDataFilter())
        handler.addFilter(TraceIdFilter())
        logger.addHandler(handler)
        try:
            logger.info(
                "connect api_key=sk-msg-secret",
                extra={
                    "structured_diagnostic": True,
                    "api_key": "sk-extra-secret",
                    "headers": {"Authorization": "Bearer spoofed-jwt"},
                },
            )
        finally:
            logger.removeHandler(handler)
            handler.close()

        output = stream.getvalue()
        assert "sk-msg-secret" not in output
        assert "sk-extra-secret" not in output
        assert "spoofed-jwt" not in output


def test_log_diagnostic_scrubs_secret_trace_id_in_envelope_and_payload() -> None:
    stream = io.StringIO()
    diag_logger = logging.getLogger("test.diagnostic.secret_trace")
    diag_logger.handlers.clear()
    diag_logger.propagate = False
    diag_logger.setLevel(logging.INFO)
    handler = logging.StreamHandler(stream)
    handler.setFormatter(JsonFormatter(service_name="model-service"))
    handler.addFilter(SensitiveDataFilter())
    handler.addFilter(TraceIdFilter())
    diag_logger.addHandler(handler)

    try:
        log_diagnostic(
            diag_logger,
            logging.WARNING,
            {"event": "provider_failed", "trace_id": "sk-trace-secret"},
            secrets=("sk-trace-secret",),
        )
    finally:
        diag_logger.removeHandler(handler)
        handler.close()

    envelope = json.loads(stream.getvalue().strip())
    assert envelope["trace_id"] == "***"
    body = json.loads(envelope["message"])
    assert body["trace_id"] == "***"


def test_formatters_redact_bare_auth_proxy_and_compound_credential_fields() -> None:
    extras = {
        "trace_id": "trace-1",
        "auth": "raw-auth-secret",
        "proxy-authorization": "raw-proxy-dash",
        "proxy_authorization": "raw-proxy-underscore",
        "authorization_header": "raw-auth-header",
        "client_secret_value": "raw-client-secret",
        "x_api_key_header": "raw-api-key-header",
        "access_tokens": ["tok-1", "tok-2"],
        "api_key_id": "ak-public-id-42",
        "secret_id": "sec-public-1",
        "token_count": 5,
        "auth_method": "oauth2",
        "max_tokens": 2048,
        "prompt_tokens": 120,
        "completion_tokens": 45,
        "total_tokens": 165,
        "token_usage": 165,
        "tokens_used": 165,
        "tokens_remaining": 835,
        "token_limit": 1000,
    }

    json_payload = json.loads(
        JsonFormatter(service_name="gateway-service").format(_make_record("auth", extra=extras))
    )
    for key in (
        "auth",
        "proxy-authorization",
        "proxy_authorization",
        "authorization_header",
        "client_secret_value",
        "x_api_key_header",
        "access_tokens",
    ):
        assert json_payload[key] == "***", key
    assert json_payload["api_key_id"] == "ak-public-id-42"
    assert json_payload["secret_id"] == "sec-public-1"
    assert json_payload["token_count"] == 5
    assert json_payload["auth_method"] == "oauth2"
    assert json_payload["max_tokens"] == 2048
    assert json_payload["prompt_tokens"] == 120
    assert json_payload["completion_tokens"] == 45
    assert json_payload["total_tokens"] == 165
    assert json_payload["token_usage"] == 165
    assert json_payload["tokens_used"] == 165
    assert json_payload["tokens_remaining"] == 835
    assert json_payload["token_limit"] == 1000

    text_rendered = TextFormatter().format(_make_record("auth", extra=extras))
    for secret in (
        "raw-auth-secret",
        "raw-proxy-dash",
        "raw-proxy-underscore",
        "raw-auth-header",
        "raw-client-secret",
        "raw-api-key-header",
        "tok-1",
        "tok-2",
    ):
        assert secret not in text_rendered
    assert "api_key_id=ak-public-id-42" in text_rendered
    assert "secret_id=sec-public-1" in text_rendered
    assert "token_count=5" in text_rendered
    assert "auth_method=oauth2" in text_rendered
    assert "max_tokens=2048" in text_rendered
    assert "prompt_tokens=120" in text_rendered
    assert "completion_tokens=45" in text_rendered
    assert "total_tokens=165" in text_rendered
    assert "token_usage=165" in text_rendered
    assert "tokens_used=165" in text_rendered
    assert "tokens_remaining=835" in text_rendered
    assert "token_limit=1000" in text_rendered
