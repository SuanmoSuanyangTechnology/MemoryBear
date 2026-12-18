"""Inbound job for workspace memory totals."""

from collections.abc import Mapping
from typing import Any

from src.application.memory_increment import WriteAllWorkspacesMemory
from src.application.ports.jobs import JobSpec, ResourceClass
from src.application.shared.background import BackgroundWorkResult


class WriteAllWorkspacesMemoryJob:
    spec = JobSpec(resource_class=ResourceClass.BULK)

    def __init__(self, use_case: WriteAllWorkspacesMemory) -> None:
        self._use_case = use_case

    @staticmethod
    def bind_payload() -> dict[str, object]:
        return {}

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> BackgroundWorkResult:
        return self._use_case.execute(attempt_token=attempt_token)
