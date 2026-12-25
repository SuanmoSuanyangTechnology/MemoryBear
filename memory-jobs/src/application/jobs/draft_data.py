"""Inbound handler for cleaning one draft end user."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from src.application.draft_data.clean import DraftDataCleanUseCases
from src.application.jobs.payload import required_text
from src.application.ports.jobs import JobSpec, ResourceClass
from src.application.shared.background import BackgroundWorkResult


def _end_user_id(payload: Mapping[str, Any]) -> UUID:
    raw = required_text(payload, "end_user_id")
    try:
        return UUID(raw)
    except ValueError as exc:
        raise ValueError(f"invalid end_user_id: {raw!r}") from exc


class CleanDraftDataJob:
    # API parity: the legacy task inherited task_acks_late=True, and this unit
    # is idempotent through its conditional UPDATE and empty-graph delete.
    # No transport-level retry (registry sets max_retries=0); a failed unit is
    # left until the next daily scan, matching the API task's behaviour.
    spec = JobSpec(resource_class=ResourceClass.BULK, acks_late=True)

    def __init__(self, use_cases: DraftDataCleanUseCases) -> None:
        self._use_cases = use_cases

    @staticmethod
    def bind_payload(*, end_user_id: str) -> dict[str, object]:
        return {"end_user_id": end_user_id}

    def handle(
        self, payload: Mapping[str, Any], *, attempt_token: str
    ) -> BackgroundWorkResult:
        del attempt_token
        return self._use_cases.clean(_end_user_id(payload))
