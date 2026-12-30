"""Central logging setup: one root handler, trace injection, redaction, text/json."""

from __future__ import annotations

import json
import logging
import sys
import threading
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

from .redaction import (
    _is_credential_field,
    redact_argument,
    redact_extra_field,
    redact_extra_value,
    redact_for_log,
)
from .trace import get_trace_id

_HANDLER_MARKER = "_observability_core_handler"
_TRUSTED_DIAGNOSTIC_TOKEN = object()
_TRUSTED_DIAGNOSTIC_ATTR = "_observability_structured_diagnostic_token"
_configure_lock = threading.Lock()
_TEXT_FORMAT = "%(asctime)s %(levelname)s [%(trace_id)s] %(name)s %(message)s"
_DATE_FORMAT = "%Y-%m-%d %H:%M:%S"
_DEFAULT_NOISY_LOGGERS = ("httpx", "httpcore")
_STANDARD_ATTRS = frozenset(
    {
        "name",
        "msg",
        "args",
        "levelname",
        "levelno",
        "pathname",
        "filename",
        "module",
        "exc_info",
        "exc_text",
        "stack_info",
        "lineno",
        "funcName",
        "created",
        "msecs",
        "relativeCreated",
        "thread",
        "threadName",
        "processName",
        "process",
        "taskName",
        "asctime",
        "message",
        "trace_id",
        "structured_diagnostic",
        "color_message",
    }
)


def _extra_fields(record: logging.LogRecord) -> dict[str, Any]:
    return {
        key: value
        for key, value in record.__dict__.items()
        if key not in _STANDARD_ATTRS and not key.startswith("_")
    }


def _is_trusted_diagnostic(record: logging.LogRecord) -> bool:
    return getattr(record, _TRUSTED_DIAGNOSTIC_ATTR, None) is _TRUSTED_DIAGNOSTIC_TOKEN


class SensitiveDataFilter(logging.Filter):
    """Redact credentials before a record reaches a formatter."""

    def filter(self, record: logging.LogRecord) -> bool:
        if _is_trusted_diagnostic(record):
            return True
        if record.args:
            record.args = redact_argument(record.args)
        # Interpolate before redaction so masking password=%s cannot leave an
        # unused argument and make the logging formatter drop the entire event.
        record.msg = redact_for_log(record.getMessage())
        record.args = ()
        return True


class TraceIdFilter(logging.Filter):
    """Attach the current trace ID to every log record."""

    def filter(self, record: logging.LogRecord) -> bool:
        if not getattr(record, "trace_id", None):
            record.trace_id = get_trace_id()
        return True


class OtelTraceFilter(TraceIdFilter):
    def __init__(self):
        super().__init__()
        try:
            from opentelemetry.trace import get_current_span
        except ImportError:
            get_current_span = None
        self.current = get_current_span

    def filter(self, record: logging.LogRecord) -> bool:
        ctx = self.current().get_span_context() if self.current else None
        if ctx and ctx.is_valid:
            record.trace_id = f"{ctx.trace_id:032x}"
            # Replace the completion template's trace argument before redaction.
            if getattr(record, '_completion_trace', False) and record.args:
                record.args = (record.args[0], record.trace_id, *record.args[2:])
            record.span_id = f"{ctx.span_id:016x}"
        else:
            record.trace_id = getattr(record, 'trace_id', None) or get_trace_id() or '-'
            record.span_id = '-'
        return True


class RedactingFormatter(logging.Formatter):
    """Redact the final formatted message, including exception text."""

    def format(self, record: logging.LogRecord) -> str:
        if _is_trusted_diagnostic(record):
            return super().format(record)
        return redact_for_log(super().format(record))


class TextFormatter(RedactingFormatter):
    def __init__(self) -> None:
        super().__init__(_TEXT_FORMAT, datefmt=_DATE_FORMAT)

    def format(self, record: logging.LogRecord) -> str:
        rendered = super().format(record)
        extras = _extra_fields(record)
        if extras:
            suffix = " ".join(
                f"{key}={redact_extra_field(key, value)}" for key, value in extras.items()
            )
            rendered = f"{rendered} {suffix}"
        return rendered


class JsonFormatter(logging.Formatter):
    def __init__(self, *, service_name: str, instance: str | None = None) -> None:
        super().__init__()
        self.service_name = service_name
        self.instance = instance

    def format(self, record: logging.LogRecord) -> str:
        trusted_diagnostic = _is_trusted_diagnostic(record)
        raw_trace_id = getattr(record, "trace_id", "")
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=UTC).isoformat(),
            "level": record.levelname,
            "service": self.service_name,
            "instance": self.instance,
            "logger": record.name,
            "trace_id": redact_for_log(raw_trace_id) if raw_trace_id else "",
        }
        extras = _extra_fields(record)
        event = extras.pop("event", "log")
        payload["event"] = redact_extra_value(event)
        message = record.getMessage()
        if not trusted_diagnostic:
            message = redact_for_log(message)
        payload["message"] = message
        for key, value in extras.items():
            if key in payload:
                continue
            payload[key] = redact_extra_field(key, value)
        if record.exc_info:
            exc_text = record.exc_text or self.formatException(record.exc_info)
            payload["exception"] = redact_for_log(exc_text)
        elif record.exc_text:
            payload["exception"] = redact_for_log(record.exc_text)
        if record.stack_info:
            stack_text = self.formatStack(record.stack_info)
            payload["stack_info"] = redact_for_log(stack_text)
        return json.dumps(payload, ensure_ascii=False, default=str)


def log_diagnostic(
    target: logging.Logger,
    level: int,
    payload: Mapping[str, Any],
    *,
    secrets: Collection[str] = (),
) -> None:
    """Redact fields once, then emit a single JSON-encoded diagnostic event."""
    non_empty_secrets = tuple(
        sorted(
            {secret for secret in secrets if isinstance(secret, str) and secret},
            key=len,
            reverse=True,
        )
    )

    def scrub_text(text: str) -> str:
        for secret in non_empty_secrets:
            text = text.replace(secret, "***")
        return redact_for_log(text)

    def clean(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {
                key: "***" if _is_credential_field(str(key)) else clean(item)
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [clean(item) for item in value]
        if isinstance(value, str):
            return scrub_text(value)
        return value

    cleaned_payload = clean(payload)
    cleaned_trace_id = (
        cleaned_payload.get("trace_id") if isinstance(cleaned_payload, Mapping) else None
    )
    if isinstance(cleaned_trace_id, str) and cleaned_trace_id:
        trace_id = cleaned_trace_id
    else:
        active_trace_id = get_trace_id()
        trace_id = scrub_text(active_trace_id) if active_trace_id else ""
    target.log(
        level,
        "%s",
        json.dumps(
            cleaned_payload,
            ensure_ascii=False,
            default=lambda obj: scrub_text(str(obj)),
        ),
        extra={_TRUSTED_DIAGNOSTIC_ATTR: _TRUSTED_DIAGNOSTIC_TOKEN, "trace_id": trace_id},
    )


def _capture_uvicorn_logging() -> None:
    for name in ("uvicorn", "uvicorn.error"):
        target = logging.getLogger(name)
        for handler in list(target.handlers):
            target.removeHandler(handler)
            handler.close()
        target.propagate = True
    access = logging.getLogger("uvicorn.access")
    for handler in list(access.handlers):
        access.removeHandler(handler)
        handler.close()
    access.propagate = False
    access.disabled = True


def setup_logging(
    *,
    service_name: str,
    level: str | int = "INFO",
    log_format: str = "text",
    instance: str | None = None,
    stream=None,
    capture_uvicorn: bool = True,
    otel: bool = False,
    noisy_loggers: Sequence[str] | None = None,
) -> None:
    """Install one stdout handler on root; idempotent across repeated calls."""

    resolved_level = (
        level
        if isinstance(level, int) and not isinstance(level, bool)
        else getattr(logging, str(level).strip().upper(), logging.INFO)
    )
    chosen = str(log_format).strip().lower()
    if chosen not in ("text", "json"):
        raise ValueError(f"log_format must be 'text' or 'json', got {log_format!r}")

    with _configure_lock:
        root = logging.getLogger()
        root.setLevel(resolved_level)
        for handler in list(root.handlers):
            if getattr(handler, _HANDLER_MARKER, False):
                root.removeHandler(handler)
                handler.close()

        handler = logging.StreamHandler(stream or sys.stdout)
        setattr(handler, _HANDLER_MARKER, True)
        handler.setLevel(resolved_level)
        if chosen == "json":
            handler.setFormatter(JsonFormatter(service_name=service_name, instance=instance))
        else:
            handler.setFormatter(TextFormatter())
        handler.addFilter(OtelTraceFilter() if otel else TraceIdFilter())
        handler.addFilter(SensitiveDataFilter())
        root.addHandler(handler)

        for name in (noisy_loggers if noisy_loggers is not None else _DEFAULT_NOISY_LOGGERS):
            logging.getLogger(name).setLevel(logging.WARNING)

        if capture_uvicorn:
            _capture_uvicorn_logging()
