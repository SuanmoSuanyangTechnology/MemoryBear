"""Inbound handlers for implicit profile and emotion updates."""

from collections.abc import Mapping
from typing import Any
from uuid import UUID

from src.application.implicit_emotions.refresh import ImplicitEmotionsUseCases
from src.application.jobs.payload import required_text, workspace_id_from
from src.application.ports.jobs import JobSpec, ResourceClass
from src.application.shared.background import BackgroundWorkResult


class RefreshImplicitEmotionsJob:
    spec = JobSpec(resource_class=ResourceClass.LLM_BOUND, acks_late=False)

    def __init__(self, use_cases: ImplicitEmotionsUseCases) -> None:
        self._use_cases = use_cases

    @staticmethod
    def bind_payload(
        *, end_user_id: str, inflight_token: str, mode: str, workspace_id: str | None = None
    ) -> dict[str, object]:
        return {
            "end_user_id": end_user_id,
            "inflight_token": inflight_token,
            "mode": mode,
            "workspace_id": workspace_id,
        }

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> BackgroundWorkResult:
        mode = required_text(payload, "mode")
        if mode not in ("refresh", "initialize"):
            raise ValueError("Invalid implicit profile task mode")
        workspace = None
        if mode == "initialize" or payload.get("workspace_id") is not None:
            workspace = workspace_id_from(payload).value
        return self._use_cases.refresh(
            UUID(required_text(payload, "end_user_id")),
            workspace,
            required_text(payload, "inflight_token"),
            mode,
        )


class InitializeImplicitEmotionsJob:
    spec = JobSpec(resource_class=ResourceClass.BULK, acks_late=False, store_result=False)

    def __init__(self, use_cases: ImplicitEmotionsUseCases) -> None:
        self._use_cases = use_cases

    @staticmethod
    def bind_payload(*, workspace_id: str, end_user_ids: list[str]) -> dict[str, object]:
        return {"workspace_id": workspace_id, "end_user_ids": end_user_ids}

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> BackgroundWorkResult:
        workspace = workspace_id_from(payload).value
        values = payload.get("end_user_ids")
        if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
            raise ValueError("end_user_ids must contain UUID strings")
        return self._use_cases.initialize(workspace, [UUID(value) for value in values])
