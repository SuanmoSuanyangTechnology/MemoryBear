"""Port of the extraction-failure alert (normal write path).

The graph write reports two kinds of trouble to the notification center when one
is configured:

* the unit failed outright (``ExtractionFailed``) — nothing was written;
* the unit committed but a branch degraded (vectors missing) — the memory exists
  and is not fully retrievable.

Both are expressed as an :class:`ExtractionAlert`; this port carries the identity
of the write it belongs to. Implementations must never raise: a broken
notification path cannot change a write's outcome, and re-raising here would
turn a committed graph into a retried (duplicated) one.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol

from src.domain.write_alerts import ExtractionAlert


@dataclass(frozen=True, slots=True)
class AlertTarget:
    """Which write an alert belongs to.

    ``operation_id`` is the API's stable ``memory_message_id`` — the dedup key
    of the alert obligation. The API skips the alert when it is missing, and so
    does every adapter here.
    """

    tenant_id: str
    workspace_id: str
    end_user_id: str
    operation_id: str
    #: Display name of the model that failed, when the caller knows it.
    model_name: str = ""


class ReportExtractionAlert(Protocol):
    """Hand one alert to whichever notification channel the build has."""

    def report(self, alert: ExtractionAlert, target: AlertTarget) -> bool: ...


__all__ = ["AlertTarget", "ReportExtractionAlert"]
