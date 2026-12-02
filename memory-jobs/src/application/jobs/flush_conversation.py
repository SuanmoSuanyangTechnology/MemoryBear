"""The fallback write sweep job.

The handler is the application's side of the task taken over from the API's
``app.tasks.flush_conversation``: it runs one :class:`FlushConversationsUseCase`
sweep and returns its counters. A lost sweep is harmless — the next run
re-enumerates the same pending conversations — so the spec does not ask for
late acknowledgement or a retry budget.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from src.application.flush_conversation import (
    FlushConversationsUseCase,
    FlushSweepReport,
)
from src.application.ports.jobs import JobHandler, JobSpec, ResourceClass


class FlushConversationJob(JobHandler):
    """Enumerate idle conversations and admit their pending graph writes."""

    spec = JobSpec(resource_class=ResourceClass.BULK, acks_late=False)

    def __init__(self, use_case: FlushConversationsUseCase) -> None:
        self._use_case = use_case

    def handle(
        self, payload: Mapping[str, Any], *, attempt_token: str
    ) -> FlushSweepReport:
        del payload
        del attempt_token
        return self._use_case.execute()


__all__ = ["FlushConversationJob"]