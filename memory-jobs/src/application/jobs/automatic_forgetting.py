"""Inbound handlers for automatic forgetting."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from src.application.forgetting.automatic import AutomaticForgettingUseCases
from src.application.jobs.payload import required_text
from src.application.ports.jobs import JobSpec, ResourceClass
from src.application.shared.background import BackgroundWorkResult


class RunAutomaticForgettingJob:
    spec = JobSpec(resource_class=ResourceClass.BULK, acks_late=False)

    def __init__(self, use_cases: AutomaticForgettingUseCases) -> None:
        self._use_cases = use_cases

    @staticmethod
    def bind_payload(*, end_user_id: str, inflight_token: str) -> dict[str, object]:
        return {"end_user_id": end_user_id, "inflight_token": inflight_token}

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> BackgroundWorkResult:
        return self._use_cases.run(
            UUID(required_text(payload, "end_user_id")), required_text(payload, "inflight_token")
        )
