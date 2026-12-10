"""Handler shared by dispatch-only background scans."""

from collections.abc import Callable, Mapping
from typing import Any

from src.application.ports.jobs import JobSpec, ResourceClass
from src.application.shared.background import BackgroundDispatchReport


class ScanBackgroundJob:
    spec = JobSpec(resource_class=ResourceClass.BULK, acks_late=False)

    def __init__(self, scan: Callable[[], BackgroundDispatchReport]) -> None:
        self._scan = scan

    @staticmethod
    def bind_payload() -> dict[str, object]:
        return {}

    def handle(self, payload: Mapping[str, Any], *, attempt_token: str) -> BackgroundDispatchReport:
        return self._scan()
