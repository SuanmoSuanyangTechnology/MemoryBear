"""Service-facing aliases for the shared failure-logging helpers."""

from __future__ import annotations

from observability_core.request_logging import log_request_failure, safe_failure_detail

__all__ = ["log_request_failure", "safe_failure_detail"]
