"""Re-embed notification-center bridge.

Open builds have no notification center, so the logging adapter records the
outcome (matching the API's "reporter unavailable, alert skipped" behaviour).
The port never raises: a broken notification path must not change job state.
"""

from __future__ import annotations

import logging

from src.domain.reembed.policies import REEMBED_FAILURE_REASONS

logger = logging.getLogger(__name__)


class LoggingReembedAlertReporter:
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
        logger.error(
            "[MemoryReembedAlert] job failure: job=%s tenant=%s workspace=%s "
            "reason=%s models=%s->%s end_users_failed=%s end_users_total=%s "
            "nodes_failed=%s nodes_total=%s processed_nodes=%s failed_nodes=%s "
            "error=%s failed_at_ms=%s",
            job_id,
            tenant_id,
            workspace_id,
            reason_code,
            old_model_name,
            new_model_name,
            failed_end_users,
            total_end_users,
            failed_nodes,
            total_nodes,
            processed_nodes,
            failed_nodes,
            error,
            failed_at_ms,
        )
        return True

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
        logger.info(
            "[MemoryReembedAlert] job completed: job=%s tenant=%s workspace=%s "
            "models=%s->%s end_users=%s nodes=%s processed=%s completed_at_ms=%s",
            job_id,
            tenant_id,
            workspace_id,
            old_model_name,
            new_model_name,
            total_end_users,
            total_nodes,
            processed_nodes,
            completed_at_ms,
        )
        return True


__all__ = ["LoggingReembedAlertReporter"]
