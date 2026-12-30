"""Extraction-alert adapters for the graph write.

Two implementations share :class:`src.application.ports.write.alerts.ReportExtractionAlert`:

- :class:`LoggingExtractionAlertReporter` — the open build: logs the diagnostic
  and does nothing else;
- :class:`MemoryEnterpriseExtractionAlertReporter` — posts it to the
  closed-source ``memory-enterprise`` service, which persists the notification
  obligation and dispatches the emit task (the same contract the API's
  ``memory_extraction_failure_reporter`` plugin fulfils in-process).

Neither raises. The API bounds its own enqueue at one second and so does the
enterprise adapter here: the service keeps the obligation even if this worker
stops waiting for the answer.
"""

from __future__ import annotations

import logging
from typing import Any, Protocol

from src.application.ports.write.alerts import AlertTarget
from src.domain.write_alerts import ExtractionAlert

logger = logging.getLogger(__name__)

#: Same bound the API applies to its in-process enqueue.
ALERT_DELIVERY_TIMEOUT_SECONDS = 1.0


class _EnterpriseAlertClient(Protocol):
    """The slice of ``MemoryEnterpriseManager`` this adapter needs."""

    @property
    def enabled(self) -> bool: ...

    def report_extraction_alert(self, **kwargs: Any) -> Any: ...


class LoggingExtractionAlertReporter:
    """Log-only implementation: the open build has no notification center."""

    def report(self, alert: ExtractionAlert, target: AlertTarget) -> bool:
        logger.warning(
            "memory_extraction_failed code=%s stage=%s impact=%s model_type=%s "
            "detail=%s tenant=%s workspace=%s end_user=%s operation=%s",
            alert.code,
            alert.stage,
            alert.impact,
            alert.model_type,
            alert.detail,
            target.tenant_id,
            target.workspace_id,
            target.end_user_id,
            target.operation_id,
        )
        return True


class MemoryEnterpriseExtractionAlertReporter:
    """Post the diagnostic to the enterprise notification center.

    Never raises: a dead notification path must not change the write's outcome
    — and re-raising would make the worker look like it failed a write that
    actually committed.
    """

    def __init__(
        self,
        client: _EnterpriseAlertClient,
        *,
        timeout_seconds: float = ALERT_DELIVERY_TIMEOUT_SECONDS,
    ) -> None:
        self._client = client
        self._timeout_seconds = timeout_seconds

    def report(self, alert: ExtractionAlert, target: AlertTarget) -> bool:
        if not target.operation_id:
            # API parity: without a stable id the obligation cannot be deduped,
            # so the alert is skipped rather than emitted twice per retry.
            logger.error(
                "memory extraction alert skipped: no operation_id "
                "code=%s end_user=%s",
                alert.code,
                target.end_user_id,
            )
            return False
        try:
            self._client.report_extraction_alert(
                tenant_id=target.tenant_id or "",
                workspace_id=target.workspace_id,
                end_user_id=target.end_user_id,
                operation_id=target.operation_id,
                error_code=alert.code,
                stage=alert.stage,
                impact=alert.impact,
                model_type=alert.model_type,
                model_name=target.model_name,
            )
        except Exception:
            logger.exception(
                "extraction alert delivery failed operation_id=%s code=%s",
                target.operation_id,
                alert.code,
            )
            return False
        return True


def build_extraction_alert_reporter(
    memory_enterprise: _EnterpriseAlertClient | None = None,
) -> (
    LoggingExtractionAlertReporter
    | MemoryEnterpriseExtractionAlertReporter
):
    """Composition entry point: enterprise build when a URL is configured."""

    if memory_enterprise is not None and memory_enterprise.enabled:
        return MemoryEnterpriseExtractionAlertReporter(memory_enterprise)
    return LoggingExtractionAlertReporter()


__all__ = [
    "ALERT_DELIVERY_TIMEOUT_SECONDS",
    "LoggingExtractionAlertReporter",
    "MemoryEnterpriseExtractionAlertReporter",
    "build_extraction_alert_reporter",
]
