"""Enterprise notification-center reporter for re-embed terminal alerts.

Posts the terminal failure/completion to ``memory-enterprise``, which persists
the re-embed obligation in the notification-center Redis and dispatches the
emit task. Never raises: a dead notification path must not change job state.
"""

from __future__ import annotations

import logging

from src.application.ports.reembed import ReembedAlertReporter
from src.domain.reembed.policies import REEMBED_FAILURE_REASONS
from src.infrastructure.memory_enterprise import MemoryEnterpriseManager
from src.infrastructure.reembed_alerts import LoggingReembedAlertReporter

logger = logging.getLogger(__name__)


class MemoryEnterpriseReembedAlertReporter(ReembedAlertReporter):
    def __init__(self, manager: MemoryEnterpriseManager) -> None:
        self._manager = manager

    def report_failure(
        self,
        *,
        job_id: str,
        tenant_id: str,
        workspace_id: str,
        reason_code: str,
        old_model_name: str | None,
        new_model_name: str | None,
        total_end_users: int,
        failed_end_users: int,
        total_nodes: int,
        processed_nodes: int,
        failed_nodes: int,
        error: str | None,
        failed_at_ms: int,
    ) -> bool:
        if reason_code not in REEMBED_FAILURE_REASONS:
            logger.error(
                "[MemoryReembedAlert] unsupported failure reason; alert skipped "
                "job=%s reason_code=%s",
                job_id,
                reason_code,
            )
            return False
        if not self._manager.enabled:
            return False
        try:
            self._manager.report_reembed_failure(
                tenant_id=tenant_id,
                job_id=job_id,
                workspace_id=workspace_id,
                reason_code=reason_code,
                old_model_name=old_model_name,
                new_model_name=new_model_name,
                total_end_users=total_end_users,
                failed_end_users=failed_end_users,
                total_nodes=total_nodes,
                processed_nodes=processed_nodes,
                failed_nodes=failed_nodes,
                error=error,
                failed_at_ms=failed_at_ms,
            )
            return True
        except Exception as exc:  # noqa: BLE001 - notifications are best effort
            logger.warning(
                "memory-enterprise reembed failure alert unavailable "
                "job=%s error=%s",
                job_id,
                type(exc).__name__,
                exc_info=True,
            )
            return False

    def report_completion(
        self,
        *,
        job_id: str,
        tenant_id: str,
        workspace_id: str,
        old_model_name: str | None,
        new_model_name: str | None,
        total_end_users: int,
        total_nodes: int,
        processed_nodes: int,
        completed_at_ms: int,
    ) -> bool:
        if not self._manager.enabled:
            return False
        try:
            self._manager.report_reembed_success(
                tenant_id=tenant_id,
                job_id=job_id,
                workspace_id=workspace_id,
                old_model_name=old_model_name,
                new_model_name=new_model_name,
                total_end_users=total_end_users,
                total_nodes=total_nodes,
                processed_nodes=processed_nodes,
                completed_at_ms=completed_at_ms,
            )
            return True
        except Exception as exc:  # noqa: BLE001 - notifications are best effort
            logger.warning(
                "memory-enterprise reembed completion alert unavailable "
                "job=%s error=%s",
                job_id,
                type(exc).__name__,
                exc_info=True,
            )
            return False


def build_reembed_alert_reporter(
    memory_enterprise: MemoryEnterpriseManager | None = None,
) -> ReembedAlertReporter:
    """Enterprise deployment gets the HTTP reporter; open build logs only."""

    if memory_enterprise is not None and memory_enterprise.enabled:
        return MemoryEnterpriseReembedAlertReporter(memory_enterprise)
    return LoggingReembedAlertReporter()


__all__ = [
    "MemoryEnterpriseReembedAlertReporter",
    "build_reembed_alert_reporter",
]
