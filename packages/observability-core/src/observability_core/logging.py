"""Central logging setup: one root handler, trace injection, redaction, text/json."""

from __future__ import annotations

import json
import logging
import sys
import threading
from collections.abc import Collection, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

from .redaction import _is_credential_field, redact_argument, redact_for_log
from .trace import get_trace_id

_HANDLER_MARKER = "_observability_core_handler"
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


class SensitiveDataFilter(logging.Filter):
    """Redact credentials before a record reaches a formatter."""

    def filter(self, record: logging.LogRecord) -> bool:
        if getattr(record, "structured_diagnostic", False):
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
        if not hasattr(record, "trace_id"):
            record.trace_id = get_trace_id()
        return True


class RedactingFormatter(logging.Formatter):
    """Redact the final formatted message, including exception text."""

    def format(self, record: logging.LogRecord) -> str:
        if getattr(record, "structured_diagnostic", False):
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
                f"{key}={redact_for_log(value)}" for key, value in extras.items()
            )
            rendered = f"{rendered} {suffix}"
        return rendered


class JsonFormatter(logging.Formatter):
    def __init__(self, *, service_name: str, instance: str | None = None) -> None:
        super().__init__()
        self.service_name = service_name
        self.instance = instance

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.fromtimestamp(record.created, tz=timezone.utc).isoformat(),
            "level": record.levelname,
            "service": self.service_name,
            "instance": self.instance,
            "logger": record.name,
            "trace_id": getattr(record, "trace_id", ""),
        }
        extras = _extra_fields(record)
        payload["event"] = extras.pop("event", "log")
        message = record.getMessage()
        if not getattr(record, "structured_diagnostic", False):
            message = redact_for_log(message)
        payload["message"] = message
        for key, value in extras.items():
            payload[key] = (
                redact_for_log(value) if not isinstance(value, (int, float, bool)) else value
            )
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False, default=str)


def log_diagnostic(
    target: logging.Logger,
    level: int,
    payload: Mapping[str, Any],
    *,
    secrets: Collection[str] = (),
) -> None:
    """Redact fields once, then emit a single JSON-encoded diagnostic event."""

    def clean(value: Any) -> Any:
        if isinstance(value, Mapping):
            return {
                key: "***" if _is_credential_field(str(key)) else clean(item)
                for key, item in value.items()
            }
        if isinstance(value, (list, tuple)):
            return [clean(item) for item in value]
        if isinstance(value, str):
            for secret in secrets:
                value = value.replace(secret, "***")
            return redact_for_log(value)
        return value

    target.log(
        level,
        "%s",
        json.dumps(clean(payload), ensure_ascii=False, default=str),
        extra={"structured_diagnostic": True, "trace_id": payload.get("trace_id", "")},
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
    noisy_loggers: Sequence[str] | None = None,
) -> None:
    """Install one stdout handler on root; idempotent across repeated calls."""

    resolved_level = (
        level if isinstance(level, int) else getattr(logging, str(level).upper(), logging.INFO)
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
        handler.addFilter(SensitiveDataFilter())
        handler.addFilter(TraceIdFilter())
        root.addHandler(handler)

        for name in (noisy_loggers if noisy_loggers is not None else _DEFAULT_NOISY_LOGGERS):
            logging.getLogger(name).setLevel(logging.WARNING)

        if capture_uvicorn:
            _capture_uvicorn_logging()
