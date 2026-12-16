"""Extraction-failure alerts over the optional memory-enterprise service.

The enterprise manager is transport only. This adapter owns the best-effort
policy for fast writes: an unavailable or rejecting alert receiver must never
fail the memory write that already produced a Dialogue.
"""

from __future__ import annotations

import logging

import httpx

from src.application.ports.write.extraction_alert import ExtractionAlertReporter
from src.infrastructure.memory_enterprise import MemoryEnterpriseManager

logger = logging.getLogger(__name__)


class MemoryEnterpriseExtractionAlerts(ExtractionAlertReporter):
    """Implement ``ExtractionAlertReporter`` against memory-enterprise."""

    def __init__(self, manager: MemoryEnterpriseManager) -> None:
        self._manager = manager

    def report(
        self,
        *,
        tenant_id: str,
        workspace_id: str,
        end_user_id: str,
        operation_id: str,
        error_code: str,
        stage: str,
        impact: str,
        model_type: str,
        model_name: str | None = None,
    ) -> bool:
        if not self._manager.enabled:
            return False
        try:
            self._manager.report_extraction_alert(
                tenant_id=tenant_id,
                workspace_id=workspace_id,
                end_user_id=end_user_id,
                operation_id=operation_id,
                error_code=error_code,
                stage=stage,
                impact=impact,
                model_type=model_type,
                model_name=model_name,
            )
            return True
        except (httpx.HTTPError, httpx.InvalidURL, ValueError) as exc:
            logger.warning(
                "memory-enterprise extraction alert unavailable error=%s",
                type(exc).__name__,
                exc_info=True,
                extra={
                    "event": "enterprise_extraction_alert_failed",
                    "exception_type": type(exc).__name__,
                },
            )
            return False


__all__ = ["MemoryEnterpriseExtractionAlerts"]
