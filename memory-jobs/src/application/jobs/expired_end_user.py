"""Inbound handler for soft-deleting one expired temporary end user."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from src.application.expired_end_user.soft_delete import ExpiredEndUserUseCases
from src.application.jobs.payload import required_text
from src.application.ports.jobs import JobSpec, ResourceClass
from src.application.shared.background import BackgroundWorkResult


def _end_user_id(payload: Mapping[str, Any]) -> UUID:
    raw = required_text(payload, "end_user_id")
    try:
        return UUID(raw)
    except ValueError as exc:
        raise ValueError(f"invalid end_user_id: {raw!r}") from exc


class DeleteExpiredEndUserJob:
    spec = JobSpec(resource_class=ResourceClass.QUICK, acks_late=False)

    def __init__(self, use_cases: ExpiredEndUserUseCases) -> None:
        self._use_cases = use_cases

    @staticmethod
    def bind_payload(*, end_user_id: str, inflight_token: str) -> dict[str, object]:
        return {"end_user_id": end_user_id, "inflight_token": inflight_token}

    def handle(
        self, payload: Mapping[str, Any], *, attempt_token: str
    ) -> BackgroundWorkResult:
        del attempt_token
        return self._use_cases.delete(
            _end_user_id(payload),
            required_text(payload, "inflight_token"),
        )
