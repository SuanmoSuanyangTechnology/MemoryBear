"""Best-effort reporter for extraction failures outside the API process."""

from __future__ import annotations

from typing import Protocol


class ExtractionAlertReporter(Protocol):
    """Report one extraction failure so the notification center can alert."""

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
        """Return whether the enterprise alert receiver accepted the alert."""
        ...


__all__ = ["ExtractionAlertReporter"]
