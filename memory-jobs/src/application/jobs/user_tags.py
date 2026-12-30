"""Inbound handlers for user tag refresh."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from src.application.jobs.payload import required_text, workspace_id_from
from src.application.ports.jobs import JobSpec, ResourceClass
from src.application.shared.background import BackgroundWorkResult
from src.application.user_tags.refresh import UserTagsUseCases


class RefreshUserTagsJob:
    spec = JobSpec(resource_class=ResourceClass.QUICK, acks_late=False)

    def __init__(self, use_cases: UserTagsUseCases) -> None:
        self._use_cases = use_cases

    @staticmethod
    def bind_payload(
        *, workspace_id: str, end_user_id: str, inflight_token: str
    ) -> dict[str, object]:
        return {
            "workspace_id": workspace_id,
            "end_user_id": end_user_id,
            "inflight_token": inflight_token,
        }

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> BackgroundWorkResult:
        return self._use_cases.refresh(
            workspace_id_from(payload).value,
            UUID(required_text(payload, "end_user_id")),
            required_text(payload, "inflight_token"),
        )
