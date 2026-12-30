"""Celery-independent AI personality handlers."""

from collections.abc import Mapping
from typing import Any

from src.application.ai_personality.refresh import PersonalityUseCases
from src.application.jobs.payload import required_text
from src.application.ports.jobs import JobSpec, ResourceClass
from src.application.shared.background import BackgroundWorkResult


class ScanPersonalityJob:
    spec = JobSpec(resource_class=ResourceClass.BULK, acks_late=False)

    def __init__(self, use_cases: PersonalityUseCases) -> None:
        self._use_cases = use_cases

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> BackgroundWorkResult:
        return self._use_cases.scan()


class ExtractPersonalityJob:
    spec = JobSpec(resource_class=ResourceClass.LLM_BOUND, acks_late=False)

    def __init__(self, use_cases: PersonalityUseCases) -> None:
        self._use_cases = use_cases

    @staticmethod
    def bind_payload(
        end_user_id: str, workspace_id: str, expected_source_version: str | None, lock_token: str
    ) -> dict[str, object]:
        return {
            "end_user_id": end_user_id,
            "workspace_id": workspace_id,
            "expected_source_version": expected_source_version,
            "lock_token": lock_token,
        }

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> BackgroundWorkResult:
        return self._use_cases.extract(
            required_text(payload, "end_user_id"),
            required_text(payload, "workspace_id"),
            payload["expected_source_version"],
            required_text(payload, "lock_token"),
            attempt_token,
        )
